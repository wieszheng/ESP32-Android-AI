#!/usr/bin/env python3
"""P0-3 offline contract probe: device_status capability negotiation + stop.

Static guards keep the advertised key/modifier lists honest against the real
firmware source. Runtime checks drive the mock daemon and spy on
`ResilientSession.command` to prove `device_status` sends NO board command and
`stop` sends exactly one `reset` (release-only, no input injection).

    python scripts/p0-status-probe.py
"""
from __future__ import annotations

import asyncio
import codecs
import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["ANDROID_AGENT_TRANSPORT"] = "mock"
os.environ["ANDROID_AGENT_HOME"] = tempfile.mkdtemp(prefix="androidagent-status-probe-")
os.environ["ANDROID_AGENT_SCRCPY"] = "0"

from host import config as C                 # noqa: E402
from host import capabilities as CAP         # noqa: E402
from host import daemon as D                 # noqa: E402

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


def tool(srv, i: int, name: str, args: dict | None = None):
    return rpc(srv, i, "tools/call", {"name": name, "arguments": args or {}})


# --- static guards: capability negotiation must not lie ----------------------

def static_checks() -> None:
    cpp = (ROOT / "firmware" / "src" / "command.cpp").read_text(encoding="utf-8")
    block = cpp.split("static const KeyName kKeyNames[] = {", 1)[1].split("};", 1)[0]
    # C++ writes the backslash key as "\\\\" in source; decode the escape
    # before comparing with the host-side capability list.
    fw_keys = {codecs.decode(k, "unicode_escape")
               for k in re.findall(r'\{"([^"]+)"\s*,', block)}
    ck("KEY_NAMES mirrors firmware kKeyNames[]",
       fw_keys == set(CAP.KEY_NAMES),
       f"fw-only={sorted(fw_keys - set(CAP.KEY_NAMES))} "
       f"host-only={sorted(set(CAP.KEY_NAMES) - fw_keys)}")
    pc = cpp.split("static bool pressCombo(", 1)[1].split("\n}", 1)[0]
    fw_mods = set(re.findall(r'equalsIgnoreCase\("(\w+)"\)', pc))
    ck("MODIFIERS mirrors firmware pressCombo()",
       fw_mods == set(CAP.MODIFIERS),
       f"fw={sorted(fw_mods)} host={sorted(CAP.MODIFIERS)}")
    reset = cpp.split('if (cmd == "reset")', 1)[1].split("}", 1)[0]
    ck("firmware reset releases ALL held HID state",
       "ble_hid_release_all()" in reset and "holdUntil = 0" in reset)

    act = (ROOT / "host" / "actions.py").read_text(encoding="utf-8")
    emergency = act.split("async def emergency_release", 1)[1].split(
        "async def wake", 1)[0]
    ck("emergency_release sends the reset command",
       'self._cmd("reset")' in emergency)
    ck("emergency_release issues exactly one command (reset) and no press/click",
       emergency.count("self._cmd(") == 1 and
       'self._cmd("click")' not in emergency and
       'self._cmd("press")' not in emergency and
       'self._cmd("reset")' in emergency)

    dm = (ROOT / "host" / "daemon.py").read_text(encoding="utf-8")
    stop_block = dm.split("async def _stop", 1)[1].split("def _link_status", 1)[0]
    ck("stop invalidates observations", "invalidate_all" in stop_block)
    ck("stop calls emergency_release", "emergency_release" in stop_block)
    ck("stop keeps the BLE link", "linkKept" in stop_block)
    ck("stop never injects adb input",
       "shell input" not in stop_block and "keyevent" not in stop_block)
    ck("device_status is a local tool",
       "device_status" in D.LOCAL_TOOLS and "device_status" not in D.DEVICE_TOOLS)
    ck("stop is registered as async-local", "stop" in D.ASYNC_LOCAL_TOOLS)


# --- runtime checks (mock transport) ----------------------------------------

async def daemon_checks() -> None:
    rt = D.Runtime()
    await rt.start()
    srv = D.MCPServer(rt)
    i = 0

    async def call(name, args=None):
        nonlocal i
        i += 1
        return await tool(srv, i, name, args)

    sent: list[str] = []
    original = rt.session.command

    async def spy(line, *a, **kw):
        sent.append(line)
        return await original(line, *a, **kw)

    rt.session.command = spy       # instance attribute shadows the bound method

    tools = (await rpc(srv, 900, "tools/list"))["result"]["tools"]
    names = [t["name"] for t in tools]
    ck("tools/list == 28", len(names) == 28, str(len(names)))
    ck("14 device + 14 local tools",
       len(D.DEVICE_TOOLS) == 14 and len(D.LOCAL_TOOLS) == 14)
    ck("device_status + stop are exposed",
       {"device_status", "stop"}.issubset(set(names)))
    schemas = {t["name"]: t["inputSchema"]["properties"] for t in tools}
    ck("stop accepts a reason, device_status takes no args",
       "reason" in schemas["stop"] and schemas["device_status"] == {})

    st = text_of(await call("device_status"))
    ck("device_status protocol + server version",
       st["protocolVersion"] == C.PROTOCOL_VERSION and
       st["serverVersion"] == C.SERVER_VERSION)
    ck("device_status transport + mock flag",
       st["transport"] == "mock" and st["mock"] is True)
    ck("device_status aggregates link / video / observation",
       "connected" in st["link"] and "enabled" in st["video"] and
       "strict" in st["observation"])
    ck("device_status calibration snapshot",
       st["calibration"]["pixelsPerHidUnit"] == C.PIXELS_PER_HID_UNIT and
       st["screen"]["width"] == C.SCREEN_W)
    caps = st["capabilities"]
    ck("capabilities toolCount == 28", caps["toolCount"] == 28)
    ck("capabilities input actions",
       {"tap", "path", "circle", "paste_text"}.issubset(set(caps["inputActions"])))
    ck("capabilities buttons + keys + modifiers",
       {"HOME", "BACK", "RECENTS"}.issubset(set(caps["allowedButtons"])) and
       {"enter", "tab", "esc"}.issubset(set(caps["allowedKeys"])) and
       "ctrl" in caps["allowedModifiers"])
    ck("capabilities scroll / strokes / text",
       caps["scroll"]["range"] == [-127, 127] and
       caps["strokes"]["maxCommands"] == C.STROKE_MAX_COMMANDS and
       caps["text"]["pasteKey"] == C.CLIPBOARD_PASTE_KEY)
    ck("capabilities observation + intent",
       caps["observation"]["ttlSeconds"] == C.OBSERVATION_TTL_S and
       caps["intent"]["unit"] == C.INTENT_UNIT)
    ck("capabilities advertises the emergency stop",
       caps["emergencyStop"] == "stop")
    ck("capabilities states BLE-HID-only input",
       "BLE HID" in caps["inputInjection"] and "never" in caps["inputInjection"])
    ck("device_status sends NO board command", sent == [], str(sent))

    tap = await call("tap", {"x": 540, "y": 1000})
    ck("spy is effective (tap emits board commands)",
       not tap["result"].get("isError", False) and len(sent) > 0, str(sent))
    before = len(sent)
    shot = await call("screenshot")
    oid = json.loads(shot["result"]["content"][0]["text"])["observationId"]
    ck("screenshot emits no board command", len(sent) == before, str(sent[before:]))

    stop = text_of(await call("stop", {"reason": "unit test"}))
    ck("stop reports stopped + reason", stop["stopped"] is True and
       stop["reason"] == "unit test")
    ck("stop invalidated the active observation",
       stop["observationsInvalidated"] >= 1)
    ck("stop released HID via firmware reset",
       stop["hidRelease"]["released"] is True and
       stop["hidRelease"]["firmwareCommand"] == "reset" and
       stop["hidRelease"]["error"] is None)
    ck("stop sends exactly one reset command",
       sent[before:] == ["reset"], str(sent[before:]))
    ck("stop keeps the link up",
       stop["linkKept"] is True and stop["linkConnected"] is True)
    ck("stop explains the queue semantics", "P0-8" in stop["queue"])
    after = text_of(await call("device_status"))
    ck("no active observations remain after stop",
       after["observation"]["activeCount"] == 0)
    reuse = await call("tap", {"x": 1, "y": 2, "observation_id": oid})
    ck("a stopped observation cannot be reused",
       reuse["result"].get("isError") is True and
       "invalidated" in reuse["result"]["content"][0]["text"])
    ck("device_status after stop still sends no command",
       len(sent) == before + 1, str(sent[before:]))
    await rt.close()

    # Strict mode: stop must not relax the observation requirement.
    prev = C.OBSERVATION_STRICT
    C.OBSERVATION_STRICT = True
    try:
        srt = D.Runtime()
        await srt.start()
        ssrv = D.MCPServer(srt)
        await tool(ssrv, 1, "screenshot")
        sstop = text_of(await tool(ssrv, 2, "stop"))
        ck("stop works in strict mode",
           sstop["stopped"] is True and sstop["observationsInvalidated"] == 1)
        blind = await tool(ssrv, 3, "tap", {"x": 1, "y": 1})
        ck("strict mode still enforced after stop",
           blind["result"].get("isError") is True and
           "required" in blind["result"]["content"][0]["text"])
        await srt.close()
    finally:
        C.OBSERVATION_STRICT = prev


if __name__ == "__main__":
    static_checks()
    asyncio.run(daemon_checks())
    bad = [c for c in CHECKS if not c[1]]
    for name, ok, detail in CHECKS:
        print(("  PASS  " if ok else "  FAIL  ") + name + ("" if ok else f"  [{detail}]"))
    print(f"\n{len(CHECKS) - len(bad)}/{len(CHECKS)} P0-3 status/stop assertions passed")
    sys.exit(1 if bad else 0)
