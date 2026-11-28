#!/usr/bin/env python3
"""P1-enhanced (batch 1) offline contract probe -- no board, no phone, no ADB.

Covers the three low-risk items delivered first:

  1. P0-9 boundary validation (host/validate.py + pointer.py)
  2. intent_* write side (host/intents.py, save/delete/export/import/run)
  3. automatic link recovery (host/resilience.py, inject a simulated drop)

    python scripts/p1b-probe.py
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# MUST precede importing host.*: config.py reads these at import time.
TMP_HOME = tempfile.mkdtemp(prefix="androidagent-p1b-")
os.environ["ANDROID_AGENT_TRANSPORT"] = "mock"
os.environ["ANDROID_AGENT_HOME"] = TMP_HOME
os.environ["ANDROID_AGENT_RECONNECT_DELAY"] = "0.05"
os.environ["ANDROID_AGENT_RECONNECT_MAX_DELAY"] = "0.1"

from host import config as C          # noqa: E402
from host import daemon as D          # noqa: E402
from host import intents as IT        # noqa: E402
from host import pointer as P         # noqa: E402
from host import validate as V        # noqa: E402
from host.session import CommandError # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def ck(name: str, cond, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))


def text_of(resp: dict) -> dict:
    return json.loads(resp["result"]["content"][0]["text"])


async def rpc(srv, i: int, method: str, params: dict | None = None) -> dict:
    msg = {"jsonrpc": "2.0", "id": i, "method": method}
    if params is not None:
        msg["params"] = params
    return await srv.handle(msg)


def rejects(fn, *a, **kw) -> bool:
    try:
        fn(*a, **kw)
        return False
    except (CommandError, ValueError, TypeError):
        return True


# --- P0-9 boundary validation ------------------------------------------------

def boundaries() -> None:
    # NaN / Inf must never reach round() / int() on the board path.
    ck("validate rejects NaN", rejects(V.number, float("nan"), "x"))
    ck("validate rejects Inf", rejects(V.number, float("inf"), "x"))
    ck("validate rejects bool", rejects(V.number, True, "x"))
    ck("validate rejects string", rejects(V.number, "540", "x"))
    ck("pointer px_to_hid rejects NaN", rejects(P.px_to_hid, float("nan"), 100))
    ck("pointer clamp_px rejects Inf", rejects(P.clamp_px, float("inf"), 100))
    ck("pointer clamp_hid rejects NaN", rejects(P.clamp_hid, float("nan"), 1))

    # Out-of-range coordinates clamp instead of exploding.
    ck("point clamps negative", V.point(-50, -50) == (0.0, 0.0))
    ck("point clamps huge", V.point(99999, 99999) ==
       (float(C.SCREEN_W - 1), float(C.SCREEN_H - 1)))
    ck("integer clamps count", V.integer(99, "count", 1, 5) == 5)
    ck("integer clamps amount", V.integer(-9999, "amount", -127, 127) == -127)
    ck("integer rejects fractional", rejects(V.integer, 1.5, "count", 1, 5))

    # Command-injection surfaces: control characters in any argument.
    ck("text_safety rejects newline", rejects(V.text_safety, "a\nb"))
    ck("text_safety rejects NUL", rejects(V.text_safety, "a\x00b"))
    ck("text_safety rejects long text",
       rejects(V.text_safety, "a" * (C.MAX_TYPE_TEXT_LEN + 1)))
    ck("plain_text rejects non-ASCII", rejects(V.plain_text, "中文"))
    ck("plain_text allows unicode when opted in",
       V.plain_text("中文", allow_unicode=True) == "中文")
    ck("key_combo rejects newline injection", rejects(V.key_combo, "ctrl+a\n99 home"))
    ck("key_combo accepts ctrl+a", V.key_combo("CTRL+A") == "ctrl+a")
    ck("key_combo rejects malformed", rejects(V.key_combo, "ctrl++a"))
    ck("token rejects control chars", rejects(V.token, "HOME\n", "button"))
    ck("firmware_line rejects newline",
       rejects(V.firmware_line, "type", "hello\n99 unpair"))
    ck("firmware_line rejects overlong",
       rejects(V.firmware_line, "type", "a" * (V.CMD_ARG_LIMIT + 1)))
    ck("firmware_line under CMD_MAX", len(V.firmware_line("move", "100 200 2"))
       < C.CMD_MAX_BYTES)
    ck("secret_free refuses passwords", rejects(V.secret_free, "my password is x"))


# --- intent store ------------------------------------------------------------

def intent_store() -> None:
    steps = [
        {"action": "tap", "x": 500, "y": 300},
        {"action": "type_text", "text": "hello"},
        {"action": "wait", "ms": 50},
        {"action": "swipe", "x1": 500, "y1": 800, "x2": 500, "y2": 200},
    ]
    # Legacy layout ({"name": [steps]}) is still readable.
    C.INTENTS_FILE.write_text(json.dumps({"legacy": steps}), encoding="utf-8")
    ck("legacy intents readable", IT.list_names() == ["legacy"])

    saved = IT.save("open app", steps, prompt="open the app",
                    hints=["check the title"])
    ck("intent_save returns steps", len(saved["steps"]) == 4)
    ck("intent_save persists", set(IT.list_names()) == {"legacy", "open app"})
    ck("intent_show reads back", IT.show("open app")["prompt"] == "open the app")
    ck("intent_save refuses duplicate", rejects(
        IT.save, "open app", steps))
    ck("intent_save overwrite works",
       len(IT.save("open app", steps, overwrite=True)["steps"]) == 4)

    # Strict step validation.
    ck("intent rejects unknown action", rejects(IT.save, "bad", [{"action": "rm -rf"}]))
    ck("intent rejects control chars", rejects(
        IT.save, "bad", [{"action": "type_text", "text": "a\n99 unpair"}]))
    ck("intent rejects too many steps", rejects(
        IT.save, "bad", [{"action": "wake"}] * (V.MAX_INTENT_STEPS + 1)))
    ck("intent clamps 0-1000 coords",
       IT.intent_steps if False else
       V.intent_steps([{"action": "tap", "x": 99999, "y": -5}])[0]["x"] == 1000)
    ck("intent rejects secrets in steps", rejects(
        IT.save, "bad", [{"action": "type_text", "text": "my password"}]))

    # Export / import round trip.
    blob = IT.export_all()
    ck("intent_export is JSON", json.loads(blob).get("open app") is not None)
    ck("intent_import skips existing", IT.import_data(blob)["skipped"] == ["legacy", "open app"]
       or set(IT.import_data(blob)["skipped"]) == {"legacy", "open app"})
    imported = IT.import_data(json.dumps({
        "fresh": {"steps": [{"action": "wake"}], "prompt": "wake it"}}))
    ck("intent_import adds new", "fresh" in imported["added"])
    ck("intent_import overwrite", IT.import_data(
        json.dumps({"fresh": {"steps": [{"action": "wake"}]}}),
        overwrite=True)["added"] == ["fresh"])

    # Replay argument conversion (0-1000 units -> pixels of the live frame).
    tool, args = IT.replay_args({"action": "tap", "x": 500, "y": 500}, 1080, 2376)
    ck("replay converts x", tool == "tap" and abs(args["x"] - 540) < 0.01, str(args))
    ck("replay converts y", abs(args["y"] - 1188) < 0.01, str(args))
    tool2, _ = IT.replay_args({"action": "wait", "ms": 10}, 1080, 2376)
    ck("replay maps wait", tool2 == "wait")

    deleted = IT.delete("fresh")
    ck("intent_delete removes", "fresh" not in IT.list_names() and deleted["deleted"] == "fresh")
    ck("intent_delete missing", rejects(IT.delete, "fresh"))


# --- daemon tools + recovery -------------------------------------------------

async def daemon_checks() -> None:
    rt = D.Runtime()
    await rt.start()
    srv = D.MCPServer(rt)

    r = await rpc(srv, 1, "tools/list")
    names = [t["name"] for t in r["result"]["tools"]]
    ck("daemon exposes 26 tools", len(names) == 26, str(len(names)))

    r = await rpc(srv, 2, "tools/call", {"name": "link_status", "arguments": {}})
    st = text_of(r)
    ck("link_status connected", st["connected"] is True, str(st))
    ck("link_status backend", st["backend"] == "in-process", str(st.get("backend")))
    ck("link_status exposes policy", "max_attempts" in st["policy"])
    ck("link_status no replay", st["policy"]["replay"] is False)

    # Save via MCP, then replay in dry-run (no device side effects).
    steps = [{"action": "tap", "x": 500, "y": 500},
             {"action": "type_text", "text": "hello"},
             {"action": "wake"}]
    r = await rpc(srv, 3, "tools/call", {"name": "intent_save", "arguments": {
        "name": "demo", "steps": steps, "prompt": "demo recipe"}})
    ck("MCP intent_save ok", not r["result"].get("isError", False), str(r)[:200])
    r = await rpc(srv, 4, "tools/call", {"name": "intent_list", "arguments": {}})
    ck("MCP intent_list contains demo", "demo" in text_of(r)["intents"])
    r = await rpc(srv, 5, "tools/call", {"name": "intent_run", "arguments": {
        "name": "demo", "dry_run": True}})
    run = text_of(r)
    ck("intent_run dry_run ok", run["ok"] is True and run["dry_run"] is True, str(run))
    ck("intent_run dry_run no device calls", all("args" in e for e in run["executed"]))
    ck("intent_run converts coords", abs(run["executed"][0]["args"]["x"] - 540) < 0.01)
    ck("intent_run step cap", run["total_steps"] == 3)

    # Real replay through the normal validated tool path.
    r = await rpc(srv, 6, "tools/call", {"name": "intent_run", "arguments": {
        "name": "demo", "max_steps": 3}})
    run2 = text_of(r)
    ck("intent_run executes", run2["ok"] is True and run2["ran"] == 3, str(run2))
    ck("intent_run records results", "result" in run2["executed"][0])

    # P0-9 at the MCP boundary: malformed arguments must be isError, not crashes.
    for i, (name, args) in enumerate([
        ("tap", {"x": "not-a-number", "y": 100}),
        ("tap", {"x": float("nan"), "y": 100}),
        ("type_text", {"text": "a\nb"}),
        ("press_key", {"key": "ctrl+a\n99 unpair"}),
        ("scroll", {"x": 1, "y": 1, "amount": 1.5}),
        ("intent_save", {"name": "bad", "steps": [{"action": "rm -rf"}]}),
        ("intent_run", {"name": "does-not-exist"}),
    ], 10):
        r = await rpc(srv, i, "tools/call", {"name": name, "arguments": args})
        ck(f"MCP rejects bad {name} #{i}", r["result"].get("isError") is True,
           str(r)[:160])

    # Automatic recovery from a simulated link drop (mock backend, fresh
    # in-process session -- the real ble worker path is covered by p1-smoke).
    await rt.session.simulate_drop("simulated drop for probe")
    r = await rpc(srv, 30, "tools/call", {"name": "link_status", "arguments": {}})
    st2 = text_of(r)
    ck("drop is visible immediately", st2["connected"] is False, str(st2))
    r = await rpc(srv, 31, "tools/call", {"name": "device_info", "arguments": {}})
    ck("command auto-waits for recovery", not r["result"].get("isError", False),
       str(r)[:200])
    r = await rpc(srv, 32, "tools/call", {"name": "link_status", "arguments": {}})
    st3 = text_of(r)
    ck("reconnected without daemon restart", st3["connected"] is True, str(st3))
    ck("reconnect counted", st3["reconnects"] >= 1, str(st3.get("reconnects")))
    ck("reconnect cleared error", st3["last_error"] is None, str(st3.get("last_error")))

    await rt.close()


def stdio_check() -> None:
    env = os.environ.copy()
    env["ANDROID_AGENT_TRANSPORT"] = "mock"
    env["ANDROID_AGENT_HOME"] = tempfile.mkdtemp(prefix="androidagent-p1b-stdio-")
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "link_status", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "intent_list", "arguments": {}}},
    ]
    payload = "\n".join(json.dumps(m) for m in msgs) + "\n"
    try:
        p = subprocess.run([sys.executable, "-m", "host"], cwd=str(ROOT), env=env,
                           input=payload, capture_output=True, text=True, timeout=45)
        lines = [l for l in p.stdout.splitlines() if l.startswith("{")]
        ck("stdio p1b: 3 replies", len(lines) == 3,
           f"rc={p.returncode} lines={len(lines)} stderr={p.stderr[-200:]!r}")
        if len(lines) == 3:
            objs = [json.loads(l) for l in lines]
            ck("stdio p1b: link_status", json.loads(
                objs[1]["result"]["content"][0]["text"])["connected"] is True)
            ck("stdio p1b: intent_list", json.loads(
                objs[2]["result"]["content"][0]["text"])["intents"] == [])
    except Exception as e:
        ck("stdio p1b roundtrip", False, f"{type(e).__name__}: {e}")


if __name__ == "__main__":
    boundaries()
    intent_store()
    asyncio.run(daemon_checks())
    stdio_check()
    bad = [c for c in CHECKS if not c[1]]
    for name, ok, detail in CHECKS:
        print(("  PASS  " if ok else "  FAIL  ") + name + ("" if ok else f"  [{detail}]"))
    print(f"\n{len(CHECKS) - len(bad)}/{len(CHECKS)} P1-enhanced batch-1 assertions passed")
    sys.exit(1 if bad else 0)
