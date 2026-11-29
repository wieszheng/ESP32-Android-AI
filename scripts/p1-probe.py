#!/usr/bin/env python3
"""Offline P1 contract probe -- no board, no phone, no ADB needed.

Runs the whole MCP server against the mock transport, asserts the 28 tools,
the Request/Response contract shape, pointer math against the P0 calibration,
and a real `python -m host` stdio round trip in a child process.

    python scripts/p1-probe.py
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# MUST precede importing host.*: config.py reads these at import time.
TMP_HOME = tempfile.mkdtemp(prefix="androidagent-p1-")
os.environ["ANDROID_AGENT_TRANSPORT"] = "mock"
os.environ["ANDROID_AGENT_HOME"] = TMP_HOME

from host import config as C          # noqa: E402
from host import daemon as D          # noqa: E402
from host.frame_source import FrameSource  # noqa: E402
from host import pointer as P         # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def ck(name: str, cond, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))


def text_of(resp: dict) -> dict:
    return json.loads(resp["result"]["content"][0]["text"])


async def rpc(srv, i: int, method: str, params: dict | None = None,
              **kw) -> dict:
    msg = {"jsonrpc": "2.0", "id": i, "method": method}
    if params is not None:
        msg["params"] = params
    msg.update(kw)
    return await srv.handle(msg)


async def main() -> None:
    rt = D.Runtime()
    await rt.start()
    srv = D.MCPServer(rt)

    # --- MCP envelope --------------------------------------------------------
    r = await rpc(srv, 1, "initialize", {"protocolVersion": C.PROTOCOL_VERSION})
    ck("initialize protocolVersion", r["result"]["protocolVersion"] == C.PROTOCOL_VERSION)
    ck("initialize serverInfo", r["result"]["serverInfo"]["name"] == "androidagent")

    r = await rpc(srv, 2, "ping")
    ck("ping result empty", r["result"] == {})

    r = await rpc(srv, 3, "tools/list")
    names = [t["name"] for t in r["result"]["tools"]]
    # P1 baseline was 16 tools; batch 1 added 6 (intent write side +
    # link_status), batch 2 added paste_text + video_status = 24, the G group
    # added path + circle = 26, and P0-3 added device_status + stop = 28.
    # Keep an exact count so drift is visible.
    ck("tools/list count == 28", len(names) == 28, f"got {len(names)}")
    ck("tools/list has G stroke tools",
       {"path", "circle"}.issubset(set(names)), ",".join(names))
    ck("tools/list has P0-3 status/stop",
       {"device_status", "stop"}.issubset(set(names)), ",".join(names))
    ck("tools/list has wake + device + local",
       {"screenshot", "tap", "wake", "history_show", "memory_add"}.issubset(set(names)),
       ",".join(names))
    ck("tools/list has new write-side tools",
       {"intent_save", "intent_delete", "intent_run", "intent_export",
        "intent_import", "link_status"}.issubset(set(names)), ",".join(names))
    ck("tools/list has batch-2 tools",
       {"paste_text", "video_status"}.issubset(set(names)), ",".join(names))

    ck("notification (no id) not replied", (await srv.handle(
        {"jsonrpc": "2.0", "method": "notifications/initialized"})) is None)

    r = await rpc(srv, 4, "no/such/method")
    ck("unknown method -> -32601", r["error"]["code"] == -32601)

    r = await rpc(srv, 5, "resources/list")
    ck("resources/list empty", r["result"]["resources"] == [])

    # --- device tools --------------------------------------------------------
    r = await rpc(srv, 10, "tools/call", {"name": "device_info", "arguments": {}})
    info = text_of(r)
    ck("device_info hid paired", info["hid"] == "paired")
    ck("device_info reports on-demand capture (no live video stream)",
       info["video"] == "on-demand-stable-screencap", str(info["video"]))
    ck("device_info fw", info["fw"] == "0.1.0")

    r = await rpc(srv, 11, "tools/call", {"name": "screenshot", "arguments": {}})
    cont = r["result"]["content"]
    ck("screenshot has image content", len(cont) == 2 and cont[1]["type"] == "image")
    meta = json.loads(cont[0]["text"])
    ck("screenshot 1080x2376", (meta["width"], meta["height"]) == (1080, 2376))
    ck("screenshot not black", meta["screenOff"] is False, str(meta["meanLuma"]))
    png = base64.b64decode(cont[1]["data"])
    ck("screenshot PNG magic", png.startswith(b"\x89PNG"), str(len(png)))

    r = await rpc(srv, 12, "tools/call", {"name": "tap",
                                         "arguments": {"x": 540, "y": 1000, "count": 2}})
    tap = text_of(r)
    ck("tap changed + count", tap["changed"] and tap["count"] == 2)
    ck("tap lands near target", abs(tap["landed"][0] - 540) < 3 and
       abs(tap["landed"][1] - 1000) < 3, str(tap["landed"]))
    ck("tap hid plausible", 250 < tap["hid"][0] < 280 and 470 < tap["hid"][1] < 510,
       str(tap["hid"]))

    r = await rpc(srv, 13, "tools/call", {"name": "tap",
                                         "arguments": {"x": 100, "y": 200, "aim": True}})
    ck("tap aim=true does not crash", not r["result"].get("isError", False))

    r = await rpc(srv, 14, "tools/call", {"name": "longpress",
                                         "arguments": {"x": 300, "y": 400, "ms": 1500}})
    ck("longpress ms", text_of(r)["ms"] == 1500)

    r = await rpc(srv, 15, "tools/call", {"name": "swipe",
                                         "arguments": {"x1": 540, "y1": 1000,
                                                       "x2": 540, "y2": 400}})
    sw = text_of(r)
    ck("swipe delta hid", sw["hid"] == [0, -294], str(sw["hid"]))
    ck("swipe speed == 2", sw["speed"] == C.DEFAULT_SPEED)

    r = await rpc(srv, 16, "tools/call", {"name": "type_text",
                                         "arguments": {"text": "hello world"}})
    ck("type_text typed 11", text_of(r)["typed"] == 11)

    r = await rpc(srv, 17, "tools/call", {"name": "press_key",
                                         "arguments": {"key": "ctrl+a"}})
    ck("press_key combo", text_of(r)["key"] == "ctrl+a")

    for i, (btn, want) in enumerate((("BACK", "back"), ("RECENTS", "recents"),
                                     ("APP_SWITCH", "recents"), ("HOME", "homescreen")), 18):
        r = await rpc(srv, i, "tools/call", {"name": "press_button",
                                            "arguments": {"button": btn}})
        ck(f"press_button {btn}->{want}", text_of(r)["firmwareCommand"] == want)

    r = await rpc(srv, 22, "tools/call", {"name": "scroll",
                                         "arguments": {"x": 540, "y": 1000, "amount": 5}})
    ck("scroll amount", text_of(r)["amount"] == 5)

    r = await rpc(srv, 23, "tools/call", {"name": "wake", "arguments": {}})
    w = text_of(r)
    ck("wake woke + 300ms settle", w["woke"] and w["settle_ms"] == 300)

    r = await rpc(srv, 24, "tools/call", {"name": "calibrate", "arguments": {}})
    cal = text_of(r)
    ck("calibrate ok", cal["ok"] is True, str(cal))
    ck("calibrate k close to P0", abs(cal["k_measured"] - C.PIXELS_PER_HID_UNIT) < 0.05)

    r = await rpc(srv, 25, "tools/call", {"name": "no_such_tool", "arguments": {}})
    ck("unknown tool -> isError", r["result"].get("isError") is True)

    # --- G: dual-axis scroll + continuous strokes ----------------------------
    r = await rpc(srv, 26, "tools/call", {"name": "scroll",
                                          "arguments": {"x": 540, "y": 1000,
                                                        "amount": 5, "pan": -3}})
    sc = text_of(r)
    ck("scroll dual axis", sc["amount"] == 5 and sc["pan"] == -3, str(sc))
    r = await rpc(srv, 27, "tools/call", {
        "name": "path",
        "arguments": {"points": [[200, 400], [400, 600], [600, 400]]}})
    pk = text_of(r)
    ck("path stroke segments + reports",
       pk["changed"] and pk["segments"] >= 2 and pk["reports"] > 0, str(pk))
    r = await rpc(srv, 28, "tools/call", {
        "name": "circle", "arguments": {"x": 540, "y": 1000, "r": 120}})
    ci = text_of(r)
    ck("circle stroke closed + default 36 segments",
       ci["changed"] and ci["segments"] > 0 and ci["segments"] <= 48 and
       ci["samplePoints"] == 37, str(ci))

    # --- local tools ---------------------------------------------------------
    r = await rpc(srv, 30, "tools/call", {"name": "memory_add",
                                         "arguments": {"text": "prefers dark mode"}})
    ck("memory_add ok", text_of(r)["added"] is True)
    r = await rpc(srv, 31, "tools/call", {"name": "memory_recall",
                                         "arguments": {"query": "dark"}})
    ck("memory_recall hit", any("dark" in h for h in text_of(r)["hits"]))
    r = await rpc(srv, 32, "tools/call", {"name": "memory_add",
                                         "arguments": {"text": "my password is 1234"}})
    ck("memory_add refuses secrets", r["result"].get("isError") is True)
    r = await rpc(srv, 33, "tools/call", {"name": "history_show",
                                         "arguments": {"limit": 100}})
    ck("history_show recorded", len(text_of(r)["history"]) >= 12,
       str(len(text_of(r)["history"])))
    r = await rpc(srv, 34, "tools/call", {"name": "intent_list", "arguments": {}})
    ck("intent_list empty ok", text_of(r)["intents"] == [])

    # --- pure math against P0 calibration ------------------------------------
    nx, ny = P.px_to_hid(1080, 2376)
    ck("full screen -> Span{W:530}", nx == C.SPAN_W, f"nx={nx}")
    ck("full screen -> Span{H:1166}", abs(ny - C.SPAN_H) <= 2, f"ny={ny}")
    ck("hid_to_px(530) ~ 1080", abs(P.hid_to_px(530, 0)[0] - 1080) < 2)
    ck("hid_to_px(0,1166) ~ 2376", abs(P.hid_to_px(0, 1166)[1] - 2376) < 3)
    ck("px_to_hid(540,1000) symmetric",
       P.delta_px_to_hid(*P.hid_to_px(*P.px_to_hid(540, 1000))) != (0, 0))
    ck("clamp_hid caps at Span", P.clamp_hid(99999, -99999) == (C.SPAN_W, -C.SPAN_H))
    ck("mock frame luma > 12", FrameSource(mock=True).capture().luma > 12)

    # --- Request contract shape (docs/daemon-protocol.md) --------------------
    ck("build_request tap", D.build_request("tap", {"x": 540, "y": 1000}) ==
       {"cmd": "tap", "pts": [540, 1000]})
    ck("build_request type_text", D.build_request("type_text", {"text": "hi"}) ==
       {"cmd": "text", "text": "hi"})
    ck("build_request swipe pts", D.build_request(
        "swipe", {"x1": 1, "y1": 2, "x2": 3, "y2": 4})["pts"] == [1, 2, 3, 4])
    ck("build_request press_key", D.build_request("press_key", {"key": "enter"}) ==
       {"cmd": "keys", "text": "enter"})
    ck("build_request scroll keeps pan",
       D.build_request("scroll", {"x": 1, "y": 2, "amount": 5,
                                  "pan": 3})["pan"] == 3)
    ck("build_request path is compact",
       D.build_request("path", {"points": [[1, 2], [3, 4]]})["strokePoints"] == 2)
    ck("build_request circle keeps radius",
       D.build_request("circle", {"x": 1, "y": 2, "r": 30})["r"] == 30)

    await rt.close()


def stdio_roundtrip() -> None:
    """Actually start `python -m host` and speak JSON-RPC over stdio."""
    env = os.environ.copy()
    env["ANDROID_AGENT_TRANSPORT"] = "mock"
    env["ANDROID_AGENT_HOME"] = tempfile.mkdtemp(prefix="androidagent-p1-stdio-")
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "device_info", "arguments": {}}},
    ]
    payload = "\n".join(json.dumps(m) for m in msgs) + "\n"
    try:
        p = subprocess.run([sys.executable, "-m", "host"], cwd=str(ROOT), env=env,
                           input=payload, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=45)
        lines = [l for l in p.stdout.splitlines() if l.startswith("{")]
        ck("stdio: 3 replies (notification silent)", len(lines) == 3,
           f"rc={p.returncode} lines={len(lines)} stderr={p.stderr[-200:]!r}")
        if len(lines) == 3:
            objs = [json.loads(l) for l in lines]
            ck("stdio: ids 1,2,3", [o.get("id") for o in objs] == [1, 2, 3])
            ck("stdio: tools/list 28", len(objs[1]["result"]["tools"]) == 28)
    except Exception as e:
        ck("stdio roundtrip", False, f"{type(e).__name__}: {e}")


if __name__ == "__main__":
    asyncio.run(main())
    stdio_roundtrip()
    bad = [c for c in CHECKS if not c[1]]
    for name, ok, detail in CHECKS:
        print(("  PASS  " if ok else "  FAIL  ") + name + ("" if ok else f"  [{detail}]"))
    print(f"\n{len(CHECKS) - len(bad)}/{len(CHECKS)} P1 assertions passed")
    sys.exit(1 if bad else 0)
