"""MCP server over stdio (JSON-RPC 2.0) for the ESP32 Android AI Agent.

Pure Python P1 runtime. stdout carries JSON-RPC only; every log goes to stderr.
Requests are handled serially so `screenshot` always follows the preceding
action. Set ANDROID_AGENT_TRANSPORT=mock for an offline contract check.

Contract: docs/daemon-protocol.md. Agent strategy: docs/agent-rules.md.
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
from typing import Any

from . import config as C
from . import session as S
from .actions import Actions
from .frame_source import FrameSource
from .pointer import Pointer

X = {"type": "number"}
I = {"type": "integer"}
T = {"type": "string"}
B = {"type": "boolean"}


def _schema(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props,
            "required": required or [], "additionalProperties": False}


TOOLS: list[dict] = [
    {"name": "screenshot", "description": "Capture the phone screen over ADB. Returns an image. If it is black/AOD, call wake first.",
     "inputSchema": _schema({"wait": B})},
    {"name": "tap", "description": "Tap a pixel of the last screenshot. count=2 double-taps; aim=true re-corrects using the live cursor for small targets.",
     "inputSchema": _schema({"x": X, "y": X, "count": I, "aim": B}, ["x", "y"])},
    {"name": "longpress", "description": "Press and hold at a pixel for ms (default 1500).",
     "inputSchema": _schema({"x": X, "y": X, "ms": I}, ["x", "y"])},
    {"name": "swipe", "description": "Drag from (x1,y1) to (x2,y2) with the BLE HID mouse.",
     "inputSchema": _schema({"x1": X, "y1": X, "x2": X, "y2": X}, ["x1", "y1", "x2", "y2"])},
    {"name": "type_text", "description": "Type printable ASCII via the BLE HID keyboard. Chinese is not supported yet.",
     "inputSchema": _schema({"text": T}, ["text"])},
    {"name": "press_key", "description": "Press a key combo such as enter, ctrl+a, backspace, alt+tab.",
     "inputSchema": _schema({"key": T}, ["key"])},
    {"name": "press_button", "description": "HOME / BACK / RECENTS / APP_SWITCH / VOLUP / VOLDN / MUTE / PLAYPAUSE. RECENTS uses Alt+Tab, not Consumer Control.",
     "inputSchema": _schema({"button": T}, ["button"])},
    {"name": "scroll", "description": "Scroll at a pixel; positive amount = down, range -127..127.",
     "inputSchema": _schema({"x": X, "y": X, "amount": I}, ["x", "y", "amount"])},
    {"name": "device_info", "description": "Health of cmd / hid / video plus firmware, board, diag and status.",
     "inputSchema": _schema({})},
    {"name": "calibrate", "description": "Quick in-session check of pixelsPerHidUnit. Full recalibration is scripts/calibrate-focus.py.",
     "inputSchema": _schema({})},
    {"name": "wake", "description": "Wake a screen-off phone with a net-zero +1/-1 relative mouse move. No click, no navigation.",
     "inputSchema": _schema({})},
    {"name": "history_show", "description": "Recent device tool calls recorded by this daemon.",
     "inputSchema": _schema({"limit": I})},
    {"name": "intent_list", "description": "List saved task recipes (steps use 0-1000 screen units).",
     "inputSchema": _schema({})},
    {"name": "intent_show", "description": "Show one saved task recipe by name.",
     "inputSchema": _schema({"name": T}, ["name"])},
    {"name": "memory_recall", "description": "Find remembered user preferences / app facts matching a query.",
     "inputSchema": _schema({"query": T})},
    {"name": "memory_add", "description": "Remember one short fact. Passwords and one-time codes are refused.",
     "inputSchema": _schema({"text": T}, ["text"])},
]

DEVICE_TOOLS = {t["name"] for t in TOOLS[:11]}

# Kept for docs/daemon-protocol.md compatibility: the same Request shape the
# (now retired) TS layer used to send to the Go daemon.
CMD_MAP = {
    "screenshot": "screenshot", "tap": "tap", "longpress": "longpress",
    "swipe": "swipe", "type_text": "text", "press_key": "keys",
    "press_button": "button", "scroll": "scroll", "device_info": "info",
    "calibrate": "calibrate", "wake": "wake",
}


def build_request(name: str, args: dict) -> dict:
    """MCP tool call -> daemon Request. Asserted by scripts/p1-probe.py."""
    req: dict[str, Any] = {"cmd": CMD_MAP.get(name, name)}
    if all(k in args for k in ("x1", "y1", "x2", "y2")):
        req["pts"] = [args["x1"], args["y1"], args["x2"], args["y2"]]
    elif "x" in args and "y" in args:
        req["pts"] = [args["x"], args["y"]]
    if "text" in args:
        req["text"] = args["text"]
    if "key" in args:
        req["text"] = args["key"]
    if "button" in args:
        req["text"] = args["button"]
    if "amount" in args:
        req["text"] = args["amount"]
    if "ms" in args:
        req["ms"] = args["ms"]
    if "count" in args:
        req["count"] = args["count"]
    if "aim" in args:
        req["aim"] = args["aim"]
    return req


# --- local tools -------------------------------------------------------------

def _local_call(name: str, args: dict) -> dict:
    if name == "history_show":
        limit = max(1, min(200, int(args.get("limit", 20))))
        if not C.HISTORY_FILE.exists():
            return {"history": []}
        lines = C.HISTORY_FILE.read_text(encoding="utf-8").splitlines()[-limit:]
        out = []
        for ln in lines:
            try:
                out.append(json.loads(ln))
            except Exception:
                out.append({"raw": ln})
        return {"history": out}
    if name in ("intent_list", "intent_show"):
        data = {}
        if C.INTENTS_FILE.exists():
            try:
                data = json.loads(C.INTENTS_FILE.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        if name == "intent_list":
            return {"intents": sorted(data.keys())}
        key = str(args.get("name", ""))
        if key not in data:
            raise S.CommandError(f"intent {key!r} not found")
        return {"name": key, "steps": data[key]}
    if name == "memory_recall":
        q = str(args.get("query", "")).strip().lower()
        if not C.MEMORY_FILE.exists():
            return {"query": q, "hits": []}
        lines = [l.strip() for l in C.MEMORY_FILE.read_text(
            encoding="utf-8").splitlines() if l.strip()]
        words = [w for w in re.split(r"\W+", q) if w]
        hits = [l for l in lines if not words or any(w in l.lower() for w in words)]
        return {"query": q, "hits": hits}
    if name == "memory_add":
        text = " ".join(str(args.get("text", "")).split())
        if not text:
            raise S.CommandError("memory_add: empty text")
        low = text.lower()
        if any(w in low for w in ("password", "passwd", "otp", "one-time code",
                                  "验证码", "密码", "令牌", "token")):
            raise S.CommandError("memory_add refuses secrets / one-time codes")
        with open(C.MEMORY_FILE, "a", encoding="utf-8") as f:
            f.write(text + "\n")
        return {"added": True, "text": text}
    raise S.CommandError(f"unknown local tool {name!r}")


class Runtime:
    def __init__(self) -> None:
        self.mock = C.TRANSPORT.lower() == "mock"
        self.frames = FrameSource(mock=self.mock)
        self.session: S.ReplyRouter | None = None
        self.pointer: Pointer | None = None
        self.actions: Actions | None = None

    async def start(self) -> None:
        self.session = await S.connect()
        # In mock mode there is no real cursor, so trust the calibration model.
        self.pointer = Pointer(self.session, None if self.mock else self.frames.read_pointer)
        self.actions = Actions(self.session, self.pointer, self.frames)

    async def call(self, name: str, args: dict) -> dict:
        args = args or {}
        if name not in DEVICE_TOOLS:
            return {"status": "ok", "data": _local_call(name, args)}
        assert self.actions is not None
        a = self.actions
        try:
            if name == "screenshot":
                data = await a.screenshot(args.get("wait", True))
            elif name == "tap":
                data = await a.tap(args["x"], args["y"], args.get("count", 1), args.get("aim", False))
            elif name == "longpress":
                data = await a.longpress(args["x"], args["y"], args.get("ms", 1500))
            elif name == "swipe":
                data = await a.swipe(args["x1"], args["y1"], args["x2"], args["y2"])
            elif name == "type_text":
                data = await a.type_text(args["text"])
            elif name == "press_key":
                data = await a.press_key(args["key"])
            elif name == "press_button":
                data = await a.press_button(args["button"])
            elif name == "scroll":
                data = await a.scroll(args["x"], args["y"], args["amount"])
            elif name == "device_info":
                data = await a.device_info()
            elif name == "calibrate":
                data = await a.calibrate()
            elif name == "wake":
                data = await a.wake()
            else:
                raise S.CommandError(f"unhandled tool {name!r}")
        except KeyError as e:
            raise S.CommandError(f"{name}: missing argument {e}")
        resp = {"status": "ok", "data": data}
        self._record(build_request(name, args), resp)
        return resp

    @staticmethod
    def _record(req: dict, resp: dict) -> None:
        import datetime
        row = {"ts": datetime.datetime.now().isoformat(timespec="seconds"),
               "request": req, "status": resp["status"]}
        try:
            with open(C.HISTORY_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:
            pass

    async def close(self) -> None:
        if self.session:
            await self.session.close()


class MCPServer:
    def __init__(self, runtime: Runtime) -> None:
        self.rt = runtime

    async def handle(self, msg: dict) -> dict | None:
        mid = msg.get("id")
        method = msg.get("method")
        if mid is None:
            return None  # notification: never reply
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": C.PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": C.SERVER_NAME, "version": C.SERVER_VERSION}}}
        if method == "ping":
            return {"jsonrpc": "2.0", "id": mid, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
        if method == "resources/list":
            return {"jsonrpc": "2.0", "id": mid, "result": {"resources": []}}
        if method == "prompts/list":
            return {"jsonrpc": "2.0", "id": mid, "result": {"prompts": []}}
        if method == "logging/setLevel":
            return {"jsonrpc": "2.0", "id": mid, "result": {}}
        if method == "tools/call":
            params = msg.get("params") or {}
            name = params.get("name", "")
            args = params.get("arguments") or {}
            try:
                resp = await self.rt.call(name, args)
                if resp.get("status") != "ok":
                    raise S.CommandError(resp.get("error", "unknown error"))
                data = resp["data"]
                if name == "screenshot":
                    meta = {k: v for k, v in data.items() if k != "data"}
                    content = [{"type": "text", "text": json.dumps(meta, ensure_ascii=False)},
                               {"type": "image", "data": data["data"],
                                "mimeType": "image/png"}]
                else:
                    content = [{"type": "text",
                                "text": json.dumps(data, ensure_ascii=False)}]
                return {"jsonrpc": "2.0", "id": mid, "result": {"content": content}}
            except Exception as e:
                return {"jsonrpc": "2.0", "id": mid, "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}]}}
        return {"jsonrpc": "2.0", "id": mid,
                "error": {"code": -32601, "message": f"method not found: {method}"}}


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _log(msg: str) -> None:
    sys.stderr.write(f"[androidagent] {msg}\n")
    sys.stderr.flush()


async def _amain() -> None:
    rt = Runtime()
    await rt.start()
    srv = MCPServer(rt)
    _log(f"ready transport={C.TRANSPORT} tools={len(TOOLS)}")
    loop = asyncio.get_running_loop()
    try:
        while True:
            line = await loop.run_in_executor(None, sys.stdin.readline)
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception as e:
                _emit({"jsonrpc": "2.0", "id": None,
                       "error": {"code": -32700, "message": f"parse error: {e}"}})
                continue
            resp = await srv.handle(msg)
            if resp is not None:
                _emit(resp)
    finally:
        await rt.close()


def main() -> None:
    try:
        asyncio.run(_amain())
    except KeyboardInterrupt:
        pass
