#!/usr/bin/env python3
"""Architecture S-1/S-2 offline guard: tool handler registry + content shaping.

Adding a tool must take exactly two edits (TOOLS + HANDLERS). This probe pins
that invariant, proves the MCP protocol layer no longer names a business field,
and drives every one of the 28 tools through the mock daemon.

    python scripts/s-handlers-probe.py
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["ANDROID_AGENT_TRANSPORT"] = "mock"
os.environ["ANDROID_AGENT_HOME"] = tempfile.mkdtemp(prefix="androidagent-handlers-probe-")
os.environ["ANDROID_AGENT_SCRCPY"] = "0"

from host import daemon as D                 # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def ck(name: str, cond, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))


def static_checks() -> None:
    names = [t["name"] for t in D.TOOLS]
    ck("tools/list still has 28 tools", len(names) == 28, str(len(names)))
    ck("tool names are unique", len(set(names)) == len(names))
    ck("HANDLERS covers exactly TOOLS", set(names) == set(D.HANDLERS),
       f"missing={sorted(set(names) - set(D.HANDLERS))} "
       f"extra={sorted(set(D.HANDLERS) - set(names))}")
    ck("every handler is callable",
       all(callable(h.fn) for h in D.HANDLERS.values()))
    ck("device/local partition covers all tools",
       (D.DEVICE_TOOLS | D.LOCAL_TOOLS) == set(names))
    ck("device/local are disjoint", not (D.DEVICE_TOOLS & D.LOCAL_TOOLS))
    ck("14 device + 14 local",
       len(D.DEVICE_TOOLS) == 14 and len(D.LOCAL_TOOLS) == 14,
       f"{len(D.DEVICE_TOOLS)}/{len(D.LOCAL_TOOLS)}")
    ck("INPUT_TOOLS is derived from binds",
       D.INPUT_TOOLS == frozenset(n for n, h in D.HANDLERS.items() if h.binds))
    ck("12 input tools", len(D.INPUT_TOOLS) == 12, str(len(D.INPUT_TOOLS)))
    ck("input tools are all device tools", D.INPUT_TOOLS <= D.DEVICE_TOOLS)
    ck("ASYNC_LOCAL_TOOLS unchanged",
       D.ASYNC_LOCAL_TOOLS == frozenset({"intent_run", "link_status", "stop"}),
       str(sorted(D.ASYNC_LOCAL_TOOLS)))
    ck("ASYNC_LOCAL_TOOLS are local", D.ASYNC_LOCAL_TOOLS <= D.LOCAL_TOOLS)
    ck("only screenshot is an image result",
       {n for n, h in D.HANDLERS.items() if h.content == "image"} == {"screenshot"})
    ck("every handler content is text or image",
       all(h.content in ("text", "image") for h in D.HANDLERS.values()))

    schemas = {t["name"]: t["inputSchema"] for t in D.TOOLS}
    ck("every input tool exposes observation_id",
       all("observation_id" in schemas[n]["properties"] for n in D.INPUT_TOOLS))
    ck("non-input tools do NOT expose observation_id",
       all("observation_id" not in schemas[n]["properties"]
           for n in set(names) - set(D.INPUT_TOOLS)))
    ck("additionalProperties stays false",
       all(s["additionalProperties"] is False for s in schemas.values()))

    src_handle = inspect.getsource(D.MCPServer)
    src_call = inspect.getsource(D.Runtime.call)
    src_daemon = (ROOT / "host" / "daemon.py").read_text(encoding="utf-8")
    ck("S-2: protocol layer no longer names screenshot",
       'name == "screenshot"' not in src_handle)
    ck("S-2: protocol layer delegates to format_tool_content",
       "format_tool_content" in src_handle)
    ck("S-1: Runtime.call dispatches through HANDLERS",
       "HANDLERS.get(name)" in src_call and "elif name ==" not in src_call)
    ck("S-1: legacy _local_call dispatcher is gone", "_local_call" not in src_daemon)
    ck("S-1: classification is computed, not hand-listed",
       "DEVICE_TOOLS = frozenset(n for n, h in HANDLERS.items()" in src_daemon
       and "INPUT_TOOLS = frozenset(n for n, h in HANDLERS.items()" in src_daemon
       and "ASYNC_LOCAL_TOOLS = frozenset(" in src_daemon)


def content_checks() -> None:
    data = {"changed": True, "data": "BASE64", "width": 1080, "note": "中文"}
    one = D.format_tool_content(data, image=False)
    ck("text result has one content part",
       len(one) == 1 and one[0]["type"] == "text")
    ck("text result is byte-identical JSON", json.loads(one[0]["text"]) == data)
    ck("text result keeps Unicode (ensure_ascii=False)", "中文" in one[0]["text"])
    two = D.format_tool_content(data, image=True)
    ck("image result has text + image parts",
       len(two) == 2 and two[0]["type"] == "text" and two[1]["type"] == "image")
    ck("image meta excludes the payload",
       json.loads(two[0]["text"]) ==
       {"changed": True, "width": 1080, "note": "中文"})
    ck("image part carries data + mimeType",
       two[1]["data"] == "BASE64" and two[1]["mimeType"] == "image/png")


# Minimal valid arguments for every tool. Business failures (e.g. an unknown
# intent name) are fine -- the guard only rejects a broken dispatch.
MIN_ARGS: dict[str, dict] = {
    "screenshot": {},
    "tap": {"x": 10, "y": 10},
    "longpress": {"x": 10, "y": 10},
    "swipe": {"x1": 1, "y1": 1, "x2": 2, "y2": 2},
    "type_text": {"text": "a"},
    "paste_text": {"text": "a"},
    "press_key": {"key": "enter"},
    "press_button": {"button": "HOME"},
    "scroll": {"x": 1, "y": 1, "amount": 1},
    "path": {"points": [[1, 1], [2, 2]]},
    "circle": {"x": 100, "y": 100, "r": 10, "segments": 8},
    "device_info": {},
    "calibrate": {},
    "wake": {},
    "history_show": {},
    "intent_save": {"name": "probe", "steps": []},
    "intent_list": {},
    "intent_show": {"name": "probe"},
    "intent_run": {"name": "probe"},
    "intent_export": {},
    "intent_import": {"data": "{}"},
    "intent_delete": {"name": "probe"},
    "device_status": {},
    "stop": {},
    "link_status": {},
    "video_status": {},
    "memory_recall": {"query": "probe"},
    "memory_add": {"text": "hello"},
}


async def rpc(srv, i: int, name: str, args: dict) -> dict:
    return await srv.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                             "params": {"name": name, "arguments": args}})


def first_text(resp: dict) -> str:
    parts = resp["result"].get("content") or []
    return parts[0].get("text", "") if parts else ""


async def daemon_checks() -> None:
    rt = D.Runtime()
    await rt.start()
    srv = D.MCPServer(rt)
    try:
        tl = await srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        ck("tools/list serves 28", len(tl["result"]["tools"]) == 28)
        ck("MIN_ARGS covers every tool",
           set(MIN_ARGS) == {t["name"] for t in tl["result"]["tools"]},
           f"missing={sorted({t['name'] for t in tl['result']['tools']} - set(MIN_ARGS))}")

        # History semantics: local tools are pure config, device tools recorded.
        h0 = json.loads(first_text(await rpc(srv, 2, "history_show", {})))["history"]
        await rpc(srv, 3, "link_status", {})
        h1 = json.loads(first_text(await rpc(srv, 4, "history_show", {})))["history"]
        ck("local tools are not written to history",
           len(h0) == 0 and len(h1) == 0, f"{len(h0)} -> {len(h1)}")
        await rpc(srv, 5, "tap", {"x": 10, "y": 10})
        h2 = json.loads(first_text(await rpc(srv, 6, "history_show", {})))["history"]
        ck("device tool is written to history", len(h2) == 1, str(len(h2)))

        broken = []
        for i, (name, args) in enumerate(MIN_ARGS.items(), 100):
            resp = await rpc(srv, i, name, args)
            txt = first_text(resp)
            if any(w in txt for w in ("unknown tool", "unhandled tool",
                                      "missing argument")):
                broken.append((name, txt[:120]))
        ck("all 28 tools dispatch through the registry", not broken, str(broken))

        shot = await rpc(srv, 900, "screenshot", {})
        ck("screenshot still returns text + image via the registry flag",
           len(shot["result"]["content"]) == 2
           and shot["result"]["content"][1]["type"] == "image")
        ck("screenshot meta still carries observationId",
           "observationId" in first_text(shot))

        ds = json.loads(first_text(await rpc(srv, 901, "device_status", {})))
        ck("device_status still advertises 28 tools",
           ds["capabilities"]["toolCount"] == 28,
           str(ds["capabilities"].get("toolCount")))

        unknown = await rpc(srv, 902, "no_such_tool", {})
        ck("unknown tool is rejected",
           unknown["result"].get("isError") is True
           and "unknown tool" in first_text(unknown))
        missing = await rpc(srv, 903, "tap", {"x": 1})
        ck("missing argument is still wrapped",
           missing["result"].get("isError") is True
           and "missing argument" in first_text(missing))
    finally:
        await rt.close()


if __name__ == "__main__":
    static_checks()
    content_checks()
    asyncio.run(daemon_checks())
    bad = [c for c in CHECKS if not c[1]]
    for name, ok, detail in CHECKS:
        print(("  PASS  " if ok else "  FAIL  ") + name
              + ("" if ok else f"  [{detail}]"))
    print(f"\n{len(CHECKS) - len(bad)}/{len(CHECKS)} "
          "S-level handler registry assertions passed")
    sys.exit(1 if bad else 0)
