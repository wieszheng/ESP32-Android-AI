#!/usr/bin/env python3
"""P1 real-hardware smoke test over stdio.

Starts `python -m host` as a child process and sends a small, side-effect-free
MCP conversation. Default transport is `plain` (...0000 debug GATT), which
does not need the 3-minute PAIR window and therefore does not interrupt the
Android HOGP link.

    python scripts/p1-smoke.py --transport plain --with-actions
    python scripts/p1-smoke.py --transport ble     # needs a fresh PAIR window

Only read-only / net-zero commands are used by default:
device_info, screenshot (ADB read-only), calibrate (home->move->home),
wake (REL_X +1/-1 net zero), press_button HOME (returns to launcher).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--transport", default="plain", choices=["ble", "plain", "mock"])
    ap.add_argument("--with-actions", action="store_true",
                    help="also send wake + press_button HOME (harmless)")
    ap.add_argument("--timeout", type=float, default=120.0)
    a = ap.parse_args()

    env = os.environ.copy()
    env["ANDROID_AGENT_TRANSPORT"] = a.transport
    env["ANDROID_AGENT_HOME"] = tempfile.mkdtemp(prefix="androidagent-p1-smoke-")
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")

    calls = ["initialize", "tools/list", "device_info", "screenshot", "calibrate"]
    if a.with_actions:
        calls += ["wake", "press_button HOME"]

    msgs, expected = [], []
    for i, name in enumerate(calls, 1):
        if name == "initialize":
            msgs.append({"jsonrpc": "2.0", "id": i, "method": "initialize", "params": {}})
        elif name == "tools/list":
            msgs.append({"jsonrpc": "2.0", "id": i, "method": "tools/list"})
        elif name.startswith("press_button"):
            msgs.append({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                         "params": {"name": "press_button", "arguments": {"button": "HOME"}}})
        else:
            msgs.append({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                         "params": {"name": name, "arguments": {}}})
        expected.append(name)

    payload = "\n".join(json.dumps(m) for m in msgs) + "\n"
    print(f"=== P1 smoke transport={a.transport} calls={len(calls)} ===", flush=True)
    try:
        p = subprocess.run([sys.executable, "-m", "host"], cwd=str(ROOT), env=env,
                           input=payload, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=a.timeout)
    except subprocess.TimeoutExpired:
        print("FAIL: daemon did not finish within timeout", flush=True)
        return 2

    lines = [l for l in p.stdout.splitlines() if l.startswith("{")]
    print(f"replies={len(lines)} rc={p.returncode}", flush=True)
    ok = True
    for name, line in zip(expected, lines):
        obj = json.loads(line)
        res = obj.get("result", {})
        content = res.get("content", [])
        if res.get("isError"):
            print(f"  FAIL  {name}: {content[0]['text'] if content else res}", flush=True)
            ok = False
            continue
        if name == "initialize":
            detail = f"protocol={res.get('protocolVersion')}"
        elif name == "tools/list":
            detail = f"tools={len(res.get('tools', []))}"
        elif name == "screenshot":
            meta = json.loads(content[0]["text"])
            png = base64.b64decode(content[1]["data"])
            detail = (f"{meta['width']}x{meta['height']} luma={meta['meanLuma']} "
                      f"screenOff={meta['screenOff']} mock={meta['mock']} png={len(png)}B")
            if meta.get("mock") and a.transport != "mock":
                ok = False
        else:
            detail = content[0]["text"][:220] if content else ""
        print(f"  OK    {name}: {detail}", flush=True)

    if len(lines) != len(expected):
        print(f"  FAIL  expected {len(expected)} replies, got {len(lines)}", flush=True)
        ok = False
    if p.stderr.strip():
        tail = p.stderr.strip().splitlines()[-4:]
        print("  --- daemon stderr (tail) ---", flush=True)
        for l in tail:
            print("   ", l, flush=True)
    print("=== P1 smoke PASS ===" if ok else "=== P1 smoke FAIL ===", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
