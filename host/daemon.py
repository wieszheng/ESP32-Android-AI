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
from . import resilience as R
from . import intents as IT
from . import calibration_health as CH
from . import capabilities as CAP
from .observations import ObservationStore
from .actions import Actions, BUTTONS
from .frame_source import FrameSource
from .pointer import Pointer
from .scrcpy import ScrcpySession

X = {"type": "number"}
I = {"type": "integer"}
T = {"type": "string"}
B = {"type": "boolean"}


def _schema(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props,
            "required": required or [], "additionalProperties": False}


TOOLS: list[dict] = [
    {"name": "screenshot", "description": "Capture the phone screen. Returns an image from the low-latency scrcpy stream, falling back to ADB screencap. If it is black/AOD, call wake first.",
     "inputSchema": _schema({"wait": B})},
    {"name": "tap", "description": "Tap a pixel of the last screenshot. count=2 double-taps; aim=true re-corrects using the live cursor for small targets.",
     "inputSchema": _schema({"x": X, "y": X, "count": I, "aim": B}, ["x", "y"])},
    {"name": "longpress", "description": "Press and hold at a pixel for ms (default 1500).",
     "inputSchema": _schema({"x": X, "y": X, "ms": I}, ["x", "y"])},
    {"name": "swipe", "description": "Drag from (x1,y1) to (x2,y2) with the BLE HID mouse.",
     "inputSchema": _schema({"x1": X, "y1": X, "x2": X, "y2": X}, ["x1", "y1", "x2", "y2"])},
    {"name": "type_text", "description": "Type printable ASCII via the BLE HID keyboard. For Chinese / Unicode use paste_text.",
     "inputSchema": _schema({"text": T}, ["text"])},
    {"name": "paste_text", "description": "Paste Unicode/Chinese text: writes the phone clipboard over the scrcpy control channel (data only), then presses Ctrl+V via BLE HID. adb never injects input.",
     "inputSchema": _schema({"text": T}, ["text"])},
    {"name": "press_key", "description": "Press a key combo such as enter, ctrl+a, backspace, alt+tab.",
     "inputSchema": _schema({"key": T}, ["key"])},
    {"name": "press_button", "description": "HOME / BACK / RECENTS / APP_SWITCH / VOLUP / VOLDN / MUTE / PLAYPAUSE. RECENTS uses Alt+Tab, not Consumer Control.",
     "inputSchema": _schema({"button": T}, ["button"])},
    {"name": "scroll", "description": "Scroll at a pixel. amount = vertical wheel lines (-127..127, positive = down); pan = horizontal AC Pan (-127..127, positive = right). Both axes are sent in one BLE HID report.",
     "inputSchema": _schema({"x": X, "y": X, "amount": I, "pan": I}, ["x", "y", "amount"])},
    {"name": "path", "description": "Draw one continuous stroke through 2-20 pixel points (upstream Actor 'path'): BLE HID press + N atomic relative moves + release. Needs the formal pixelsPerHidUnit calibration.",
     "inputSchema": _schema({"points": {"type": "array",
                                        "items": {"type": "array", "items": X,
                                                  "minItems": 2, "maxItems": 2},
                                        "minItems": 2,
                                        "maxItems": C.STROKE_MAX_POINTS},
                             "step": I}, ["points"])},
    {"name": "circle", "description": "Draw a circle of pixel radius r around (x,y) with a held BLE HID button (upstream Actor 'circle'). segments 8..120, default 36; r is in X units for intent steps.",
     "inputSchema": _schema({"x": X, "y": X, "r": X,
                             "segments": I, "step": I}, ["x", "y", "r"])},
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
    {"name": "intent_save", "description": "Save or replace a task recipe. steps use 0-1000 screen units; unknown actions and control characters are refused.",
     "inputSchema": _schema({"name": T, "steps": {"type": "array", "items": {"type": "object"}},
                             "prompt": T, "hints": {"type": "array", "items": T},
                             "overwrite": B}, ["name", "steps"])},
    {"name": "intent_delete", "description": "Delete a saved task recipe by name.",
     "inputSchema": _schema({"name": T}, ["name"])},
    {"name": "intent_run", "description": "Replay a saved recipe's steps against the live screen. Screenshots between steps are NOT automatic; stop_on_error aborts on the first failure.",
     "inputSchema": _schema({"name": T, "max_steps": I, "stop_on_error": B,
                             "dry_run": B}, ["name"])},
    {"name": "intent_export", "description": "Export all saved recipes as JSON.",
     "inputSchema": _schema({})},
    {"name": "intent_import", "description": "Import recipes from intent_export JSON. Existing names are skipped unless overwrite=true.",
     "inputSchema": _schema({"data": T, "overwrite": B}, ["data"])},
    {"name": "device_status", "description": "Capability negotiation + one-shot health snapshot: transport, link/video/observation state, allowed actions, keys, buttons, scroll/stroke/text limits and calibration. Local tool, sends NO board command.",
     "inputSchema": _schema({})},
    {"name": "stop", "description": "Emergency stop: invalidate every observation and send the firmware `reset` command to release all held HID keys/buttons and cancel a timed press. Emits no input event and does NOT disconnect the BLE link.",
     "inputSchema": _schema({"reason": T})},
    {"name": "link_status", "description": "Health of the board link: transport, connected state, auto-reconnect count and last error.",
     "inputSchema": _schema({})},
    {"name": "video_status", "description": "Health of the low-latency scrcpy video pipeline: ffmpeg path, decoded frame count, resolution and last-frame age.",
     "inputSchema": _schema({})},
    {"name": "memory_recall", "description": "Find remembered user preferences / app facts matching a query.",
     "inputSchema": _schema({"query": T})},
    {"name": "memory_add", "description": "Remember one short fact. Passwords and one-time codes are refused.",
     "inputSchema": _schema({"text": T}, ["text"])},
]

# P0-2: tools that change the phone state and therefore must be bound to a
# fresh screenshot in strict mode. `screenshot` / `device_info` are read-only
# observers; `calibrate` / `wake` do move or wake the device, so they count.
INPUT_TOOLS = frozenset({
    "tap", "longpress", "swipe", "type_text", "paste_text", "press_key",
    "press_button", "scroll", "path", "circle", "wake", "calibrate",
})

_OBSERVATION_PROP = {
    "observation_id": {
        "type": "string",
        "description": "Bind this action to the observationId returned by the last screenshot. Rejected if it is unknown, expired (>60 s), already consumed by an earlier input, superseded by a newer screenshot, or if the display resolution changed. External Agents should always pass it.",
    }
}
# `additionalProperties: False` means the optional argument MUST appear in the
# schema, otherwise a conforming MCP client would strip it. Injecting it here
# keeps every tool definition in one place.
for _tool in TOOLS:
    if _tool["name"] in INPUT_TOOLS:
        _tool["inputSchema"]["properties"].update(_OBSERVATION_PROP)

# Explicit sets: adding a tool must never silently re-classify another one
# (the old TOOLS[:11] slice broke as soon as a tool was inserted).
DEVICE_TOOLS = frozenset({
    "screenshot", "tap", "longpress", "swipe", "type_text", "paste_text",
    "press_key", "press_button", "scroll", "path", "circle", "device_info",
    "calibrate", "wake",
})
LOCAL_TOOLS = frozenset({
    "history_show", "intent_list", "intent_show", "intent_save",
    "intent_delete", "intent_run", "intent_export", "intent_import",
    "device_status", "stop", "link_status", "video_status",
    "memory_recall", "memory_add",
})
ASYNC_LOCAL_TOOLS = frozenset({"intent_run", "link_status", "stop"})

# Kept for docs/daemon-protocol.md compatibility: the same Request shape the
# (now retired) TS layer used to send to the Go daemon.
CMD_MAP = {
    "screenshot": "screenshot", "tap": "tap", "longpress": "longpress",
    "swipe": "swipe", "type_text": "text", "paste_text": "paste",
    "press_key": "keys", "press_button": "button", "scroll": "scroll",
    "path": "path", "circle": "circle",
    "device_info": "info", "calibrate": "calibrate", "wake": "wake",
    "intent_run": "intent_run", "link_status": "link_status",
    "video_status": "video_status",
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
    # G: dual-axis scroll + continuous strokes. Keep history compact: a
    # 20-point path is summarised by its point count, not dumped wholesale.
    if "pan" in args:
        req["pan"] = args["pan"]
    if "r" in args:
        req["r"] = args["r"]
    if "points" in args:
        req["strokePoints"] = len(args["points"])
    if "step" in args:
        req["step"] = args["step"]
    if "segments" in args:
        req["segments"] = args["segments"]
    if "ms" in args:
        req["ms"] = args["ms"]
    if "count" in args:
        req["count"] = args["count"]
    if "aim" in args:
        req["aim"] = args["aim"]
    # P0-2: keep the binding in history (short id only, no frame data).
    if "observation_id" in args:
        req["observationId"] = str(args["observation_id"])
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
    if name.startswith("intent_"):
        if name == "intent_list":
            return {"intents": IT.list_names()}
        if name == "intent_show":
            return IT.show(args.get("name", ""))
        if name == "intent_save":
            return {"saved": True, "intent": IT.save(
                args.get("name", ""), args.get("steps", []),
                args.get("prompt", ""), args.get("hints"),
                bool(args.get("overwrite", False)))}
        if name == "intent_delete":
            return {"deleted": True, **IT.delete(args.get("name", ""))}
        if name == "intent_export":
            return {"format": "json", "data": IT.export_all()}
        if name == "intent_import":
            return {"imported": True, **IT.import_data(
                args.get("data", ""), bool(args.get("overwrite", False)))}
        raise S.CommandError(f"unknown intent tool {name!r}")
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
        self.scrcpy: ScrcpySession | None = None
        # P0-2: in-memory screenshot -> action binding (no I/O, no firmware).
        self.observations = ObservationStore()

    async def start(self) -> None:
        # ResilientSession wraps the real link and auto-reconnects in a fresh
        # process after a drop; mock stays in-process for offline probes.
        self.session = await R.connect()
        # In mock mode there is no real cursor, so trust the calibration model.
        self.pointer = Pointer(self.session, None if self.mock else self.frames.read_pointer)
        # Low-latency scrcpy video + Unicode clipboard. start() is
        # non-blocking; capture() falls back to screencap until the first
        # decoded frame arrives. Mock mode keeps a no-op session so the
        # offline contract probe still exercises paste_text.
        self.scrcpy = ScrcpySession(mock=self.mock,
                                    log_path=C.SCRCPY_LOG_FILE)
        self.scrcpy.start()
        self.frames.attach_scrcpy(self.scrcpy)
        self.actions = Actions(self.session, self.pointer, self.frames, self.scrcpy)
        # E8: surface drift / stale / device-change hints at startup. The adb
        # probe is read-only and off in mock mode; a failure must never prevent
        # the MCP server from serving tools.
        if not self.mock:
            try:
                health = await asyncio.to_thread(CH.startup_assess)
                for hint in health["hints"]:
                    _log(f"calibration: {hint}")
            except Exception as e:
                _log(f"calibration check skipped: {type(e).__name__}: {e}")

    async def call(self, name: str, args: dict, *, internal: bool = False) -> dict:
        """Dispatch one MCP tool.

        `internal=True` is used by `intent_run` replay: a saved recipe is an
        explicit batch, not a blind action on a stale frame, so it does not
        have to carry an observation_id (the caller already reviewed it).
        """
        args = args or {}
        if name == "link_status":
            return {"status": "ok", "data": self._link_status()}
        if name == "video_status":
            return {"status": "ok", "data": self._video_status()}
        if name == "intent_run":
            return {"status": "ok", "data": await self._intent_run(args)}
        if name == "device_status":
            return {"status": "ok", "data": self._device_status()}
        if name == "stop":
            return {"status": "ok", "data": await self._stop(args)}
        if name not in DEVICE_TOOLS:
            return {"status": "ok", "data": _local_call(name, args)}
        assert self.actions is not None
        a = self.actions
        # P0-2: validate the binding BEFORE any HID report can leave the host.
        # A failed action does not consume the observation (the except path
        # skips the consume below), so the agent may retry the same frame.
        obs_id = args.get("observation_id")
        binding = name in INPUT_TOOLS and not internal
        if binding:
            wh = self._current_resolution()
            self.observations.validate(obs_id, *(wh or (None, None)))
        try:
            if name == "screenshot":
                data = await a.screenshot(args.get("wait", True))
                obs = self.observations.issue(
                    data["width"], data["height"], data.get("source", "screencap"))
                data.update({"observationId": obs.id, "frameTime": obs.frame_time,
                             "observationTtlSeconds": self.observations.ttl_s,
                             "observationStrict": self.observations.strict})
            elif name == "tap":
                data = await a.tap(args["x"], args["y"], args.get("count", 1), args.get("aim", False))
            elif name == "longpress":
                data = await a.longpress(args["x"], args["y"], args.get("ms", 1500))
            elif name == "swipe":
                data = await a.swipe(args["x1"], args["y1"], args["x2"], args["y2"])
            elif name == "type_text":
                data = await a.type_text(args["text"])
            elif name == "paste_text":
                data = await a.paste_text(args["text"])
            elif name == "press_key":
                data = await a.press_key(args["key"])
            elif name == "press_button":
                data = await a.press_button(args["button"])
            elif name == "scroll":
                data = await a.scroll(args["x"], args["y"], args["amount"],
                                      args.get("pan", 0))
            elif name == "path":
                data = await a.path(args["points"],
                                    args.get("step", C.DEFAULT_SPEED))
            elif name == "circle":
                data = await a.circle(args["x"], args["y"], args["r"],
                                      args.get("segments"),
                                      args.get("step", C.DEFAULT_SPEED))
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
        if binding:
            self.observations.consume(obs_id, f"{name} applied")
        self._record(build_request(name, args), resp)
        return resp

    def _current_resolution(self) -> tuple[int, int] | None:
        """Video-source size for the resolution-change guard. Reads only the
        in-memory scrcpy status -- a per-action `screencap` would cost ~500 ms.
        """
        if self.scrcpy is None:
            return None
        st = self.scrcpy.status()
        for key in ("sourceResolution", "resolution"):
            value = st.get(key)
            if isinstance(value, (list, tuple)) and len(value) == 2:
                return int(value[0]), int(value[1])
        return None

    def _device_status(self) -> dict:
        """P0-3 capability negotiation. LOCAL tool: no board command, no adb."""
        video = self._video_status()
        return {
            "protocolVersion": C.PROTOCOL_VERSION,
            "serverName": C.SERVER_NAME,
            "serverVersion": C.SERVER_VERSION,
            "transport": C.TRANSPORT,
            "mock": self.mock,
            "link": self._link_status(),
            "video": video,
            "observation": self.observations.status(),
            "screen": {
                "width": C.SCREEN_W, "height": C.SCREEN_H,
                "sourceResolution": video.get("sourceResolution"),
                "resolutionMismatch": video.get("resolutionMismatch"),
            },
            "calibration": {
                "pixelsPerHidUnit": C.PIXELS_PER_HID_UNIT,
                "interceptPx": C.INTERCEPT_PX,
                "source": C.CALIBRATION_FORMAL_SOURCE,
                "hint": video.get("calibrationHint"),
            },
            "capabilities": CAP.build(
                tool_names=[t["name"] for t in TOOLS],
                device_tools=DEVICE_TOOLS, local_tools=LOCAL_TOOLS,
                input_tools=INPUT_TOOLS, buttons=BUTTONS),
        }

    async def _stop(self, args: dict) -> dict:
        """P0-3 emergency stop.

        1. Invalidate ALL observations (no action may reuse a stale frame).
        2. Send the firmware `reset` command -- it calls ble_hid_release_all()
           and clears holdUntil, i.e. releases held buttons/keys and cancels a
           timed `press_for`. It emits NO input event and does not navigate.
        3. Report what happened. The BLE link is deliberately left up so the
           Agent can immediately resume; on a real link drop P0-8 already
           releases all HID state and clears the command queue.
        """
        reason = " ".join(str(args.get("reason", "manual stop")).split())[:80] \
            or "manual stop"
        invalidated = self.observations.invalidate_all(f"stop: {reason}")
        hid: dict[str, object] = {"attempted": True, "released": False,
                                  "firmwareCommand": "reset", "reply": None,
                                  "error": None}
        try:
            assert self.actions is not None
            res = await self.actions.emergency_release()
            hid["released"] = True
            hid["reply"] = res.get("reply")
        except Exception as e:
            # A broken link must not turn a stop into a failure: P0-8 already
            # released the HID state on disconnect. Surface it for the caller.
            hid["error"] = f"{type(e).__name__}: {e}"
        return {
            "stopped": True,
            "reason": reason,
            "observationsInvalidated": invalidated,
            "hidRelease": hid,
            "queue": (
                "daemon handles requests serially (no pending queue); firmware "
                "`reset` clears holdUntil, and P0-8 clears the firmware command "
                "queue on disconnect"),
            "linkKept": True,
            "linkConnected": self._link_status().get("connected"),
        }

    def _link_status(self) -> dict:
        sess = self.session
        if hasattr(sess, "link_state"):
            return sess.link_state()
        return {"transport": C.TRANSPORT, "connected": not getattr(sess, "broken", None),
                "reconnects": 0, "backend": "in-process", "note": "legacy session"}

    def _video_status(self) -> dict:
        if self.scrcpy is None:
            return {"enabled": False, "error": "scrcpy session not started"}
        return self.scrcpy.status()

    async def _intent_run(self, args: dict) -> dict:
        """Replay a saved recipe. Steps are converted from 0-1000 units to the
        current frame's pixels, then dispatched through the normal tool path so
        validation, history and link recovery all apply unchanged."""
        name = args.get("name", "")
        recipe = IT.show(name)
        dry = bool(args.get("dry_run", False))
        stop_on_error = bool(args.get("stop_on_error", True))
        cap = max(1, min(C.MAX_INTENT_REPLAY_STEPS,
                         int(args.get("max_steps", C.MAX_INTENT_REPLAY_STEPS))))
        steps = recipe["steps"][:cap]
        # Use the last screenshot's dimensions when available; otherwise the
        # calibrated screen size. A recipe is resolution-independent by design.
        width, height = C.SCREEN_W, C.SCREEN_H
        executed: list[dict] = []
        for i, step in enumerate(steps, 1):
            tool, pargs = IT.replay_args(step, width, height)
            entry = {"step": i, "action": step["action"], "tool": tool}
            if dry:
                entry["args"] = pargs
                executed.append(entry)
                continue
            if tool == "wait":
                await asyncio.sleep((pargs.get("ms", 300)) / 1000.0)
                entry["result"] = {"waited_ms": pargs.get("ms", 300)}
            else:
                try:
                    resp = await self.call(tool, pargs, internal=True)
                    entry["result"] = resp.get("data")
                    if resp.get("status") != "ok":
                        raise S.CommandError(str(resp.get("error", "tool failed")))
                except Exception as e:
                    entry["error"] = f"{type(e).__name__}: {e}"
                    executed.append(entry)
                    if stop_on_error:
                        return {"name": recipe["name"], "dry_run": False,
                                "ok": False, "executed": executed,
                                "total_steps": len(recipe["steps"]),
                                "ran": len(executed), "aborted_at": i}
                    continue
            executed.append(entry)
        return {"name": recipe["name"], "dry_run": dry, "ok": True,
                "executed": executed, "total_steps": len(recipe["steps"]),
                "ran": len(executed),
                "truncated": len(recipe["steps"]) > len(steps)}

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
        if self.scrcpy:
            self.scrcpy.close()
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


def _write_utf8(stream, text: str) -> None:
    """MCP stdio is a UTF-8 byte stream, independent of the OS locale.

    GitHub Actions Windows runners default to cp1252. Writing a
    json.dumps(..., ensure_ascii=False) string directly with sys.stdout.write()
    raises UnicodeEncodeError as soon as a reply contains Chinese text (e.g.
    the E8 calibration hints in device_info), which kills the whole stdio
    round trip. Encoding to bytes keeps the wire format deterministic.
    """
    buf = getattr(stream, "buffer", None)
    if buf is not None:
        buf.write(text.encode("utf-8"))
        buf.flush()
    else:
        stream.write(text)
        stream.flush()


def _emit(obj: dict) -> None:
    _write_utf8(sys.stdout,
                json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")


def _log(msg: str) -> None:
    _write_utf8(sys.stderr, f"[androidagent] {msg}\n")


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
