"""MCP server over stdio (JSON-RPC 2.0) for the ESP32 Android AI Agent.

Pure Python P1 runtime. stdout carries JSON-RPC only; every log goes to stderr.
Requests are handled serially so `screenshot` always follows the preceding
action. Set ANDROID_AGENT_TRANSPORT=mock for an offline contract check.

Contract: docs/daemon-protocol.md. Agent strategy: docs/agent-rules.md.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import sys
from typing import Any, Callable, NamedTuple

from . import config as C
from . import session as S
from . import resilience as R
from . import intents as IT
from . import calibration_health as CH
from . import capabilities as CAP
from . import diagnostics as DG
from .observations import ObservationStore
from .actions import Actions, BUTTONS
from .frame_source import FrameSource
from .pointer import Pointer
from .scrcpy import ScrcpySession
from .screen_source import ScreenSource
from .ui_hierarchy import UiHierarchy
from .device_session import DeviceSession

X = {"type": "number"}
I = {"type": "integer"}
T = {"type": "string"}
B = {"type": "boolean"}


def _schema(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props,
            "required": required or [], "additionalProperties": False}


TOOLS: list[dict] = [
    {"name": "screenshot", "description": "Capture the phone screen ON DEMAND via ADB screencap and wait for the UI to settle: consecutive frame fingerprints are compared, then the last frame is returned with stable/stale evidence. If stable=false or a STALE warning is present, do NOT act on that frame; wait and screenshot again. If it is black/AOD, call wake first. Returns observationId for binding the next action.",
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
    {"name": "device_info", "description": "Health of cmd / hid / on-demand frame capture plus firmware, board, diag and status.",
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
    {"name": "link_status", "description": "Health of the board link: transport, connected state, phase (initializing/connecting/ready/recovering/down), background recovery state (recoveryActive/recoveryAttempts/nextRetryS) and a machine-readable diagnosis with an actionable recovery step. The MCP connection stays usable while the board is offline.",
     "inputSchema": _schema({})},
    {"name": "video_status", "description": "Status of the on-demand frame capture policy and the scrcpy CONTROL-ONLY clipboard channel. No ffmpeg, no video stream, no decoded frames: screenshots are on-demand ADB screencap with stable-frame sampling. Reports clipboardWrites, resolution and control socket readiness.",
     "inputSchema": _schema({})},
    {"name": "memory_recall", "description": "Find remembered user preferences / app facts matching a query.",
     "inputSchema": _schema({"query": T})},
    {"name": "memory_add", "description": "Remember one short fact. Passwords and one-time codes are refused.",
     "inputSchema": _schema({"text": T}, ["text"])},
]

_OBSERVATION_PROP = {
    "observation_id": {
        "type": "string",
        "description": "Bind this action to the observationId returned by the last screenshot. Rejected if it is unknown, expired (>60 s), already consumed by an earlier input, superseded by a newer screenshot, or if the display resolution changed. External Agents should always pass it.",
    }
}
# Architecture S-1: HANDLERS (below) is the single source of truth for tool
# classification. DEVICE_TOOLS / LOCAL_TOOLS / INPUT_TOOLS / ASYNC_LOCAL_TOOLS
# and the observation_id schema injection are all derived from it, so adding a
# tool takes exactly two edits (TOOLS + HANDLERS) instead of four or five.
# `additionalProperties: False` means the optional argument MUST appear in the
# schema, otherwise a conforming MCP client would strip it. The injection loop
# runs once HANDLERS is built; scripts/s-handlers-probe.py guards completeness.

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


# --- tool dispatch registry (architecture S-1) -------------------------------
#
# Adding a tool now takes exactly TWO edits: one row in TOOLS (the public MCP
# schema) and one row in HANDLERS (how to produce its data). Every derived set
# below, the observation_id schema injection and the MCP content shaping are
# computed from HANDLERS, so no second list can silently drift out of sync.
# The public names (DEVICE_TOOLS / LOCAL_TOOLS / INPUT_TOOLS /
# ASYNC_LOCAL_TOOLS) are consumed by capabilities.build() and the offline
# probes; they are now computed, never hand-maintained.

class ToolHandler(NamedTuple):
    fn: Callable[..., Any]        # (rt, args) -> data dict, or an awaitable of one
    kind: str = "local"           # "device" -> recorded in the device history
    binds: bool = False           # requires a fresh observation before HID reports
    content: str = "text"         # "image" -> MCP text + image content parts


def _reg(fn: Callable[..., Any], *, kind: str = "local", binds: bool = False,
         content: str = "text") -> ToolHandler:
    return ToolHandler(fn, kind, binds, content)


# --- device handlers (14) ----------------------------------------------------

async def _h_screenshot(rt: Runtime, args: dict) -> dict:
    # MCP `screenshot` is the ONE place that must expose L2 stable-frame
    # evidence. It used to call Actions.screenshot() (a blind screencap), so
    # an external Agent could not tell an animation mid-frame from a settled
    # screen -- the exact "screenshot timing" bug from the first live task.
    wait = args.get("wait", True)
    if rt.screen is not None:
        sf = await rt.screen.capture_stable(wait=wait)
        data = sf.as_dict()
    else:
        # Background boot has not wired ScreenSource yet. Never fail the tool:
        # a single on-demand frame keeps the MCP connection usable.
        data = await rt.actions.screenshot(wait)
    obs = rt.observations.issue(
        data["width"], data["height"], data.get("source", "screencap"))
    data.update({"observationId": obs.id, "frameTime": obs.frame_time,
                 "observationTtlSeconds": rt.observations.ttl_s,
                 "observationStrict": rt.observations.strict})
    return data


async def _h_tap(rt: Runtime, args: dict) -> dict:
    return await rt.actions.tap(args["x"], args["y"],
                                args.get("count", 1), args.get("aim", False))


async def _h_longpress(rt: Runtime, args: dict) -> dict:
    return await rt.actions.longpress(args["x"], args["y"], args.get("ms", 1500))


async def _h_swipe(rt: Runtime, args: dict) -> dict:
    return await rt.actions.swipe(args["x1"], args["y1"], args["x2"], args["y2"])


async def _h_type_text(rt: Runtime, args: dict) -> dict:
    return await rt.actions.type_text(args["text"])


async def _h_paste_text(rt: Runtime, args: dict) -> dict:
    return await rt.actions.paste_text(args["text"])


async def _h_press_key(rt: Runtime, args: dict) -> dict:
    return await rt.actions.press_key(args["key"])


async def _h_press_button(rt: Runtime, args: dict) -> dict:
    return await rt.actions.press_button(args["button"])


async def _h_scroll(rt: Runtime, args: dict) -> dict:
    return await rt.actions.scroll(args["x"], args["y"], args["amount"],
                                   args.get("pan", 0))


async def _h_path(rt: Runtime, args: dict) -> dict:
    return await rt.actions.path(args["points"],
                                 args.get("step", C.DEFAULT_SPEED))


async def _h_circle(rt: Runtime, args: dict) -> dict:
    return await rt.actions.circle(args["x"], args["y"], args["r"],
                                   args.get("segments"),
                                   args.get("step", C.DEFAULT_SPEED))


async def _h_device_info(rt: Runtime, args: dict) -> dict:
    return await rt.actions.device_info()


async def _h_calibrate(rt: Runtime, args: dict) -> dict:
    return await rt.actions.calibrate()


async def _h_wake(rt: Runtime, args: dict) -> dict:
    return await rt.actions.wake()


# --- local handlers (14) -----------------------------------------------------

def _h_history_show(rt: Runtime, args: dict) -> dict:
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


def _h_intent_list(rt: Runtime, args: dict) -> dict:
    return {"intents": IT.list_names()}


def _h_intent_show(rt: Runtime, args: dict) -> dict:
    return IT.show(args.get("name", ""))


def _h_intent_save(rt: Runtime, args: dict) -> dict:
    return {"saved": True, "intent": IT.save(
        args.get("name", ""), args.get("steps", []),
        args.get("prompt", ""), args.get("hints"),
        bool(args.get("overwrite", False)))}


def _h_intent_delete(rt: Runtime, args: dict) -> dict:
    return {"deleted": True, **IT.delete(args.get("name", ""))}


async def _h_intent_run(rt: Runtime, args: dict) -> dict:
    return await rt._intent_run(args)


def _h_intent_export(rt: Runtime, args: dict) -> dict:
    return {"format": "json", "data": IT.export_all()}


def _h_intent_import(rt: Runtime, args: dict) -> dict:
    return {"imported": True, **IT.import_data(
        args.get("data", ""), bool(args.get("overwrite", False)))}


def _h_device_status(rt: Runtime, args: dict) -> dict:
    return rt._device_status()


async def _h_stop(rt: Runtime, args: dict) -> dict:
    return await rt._stop(args)


async def _h_link_status(rt: Runtime, args: dict) -> dict:
    # Kept a coroutine so the derived ASYNC_LOCAL_TOOLS set stays identical to
    # the historical explicit one ({intent_run, link_status, stop}).
    return rt._link_status()


def _h_video_status(rt: Runtime, args: dict) -> dict:
    return rt._video_status()


def _h_memory_recall(rt: Runtime, args: dict) -> dict:
    q = str(args.get("query", "")).strip().lower()
    if not C.MEMORY_FILE.exists():
        return {"query": q, "hits": []}
    lines = [l.strip() for l in C.MEMORY_FILE.read_text(
        encoding="utf-8").splitlines() if l.strip()]
    words = [w for w in re.split(r"\W+", q) if w]
    hits = [l for l in lines if not words or any(w in l.lower() for w in words)]
    return {"query": q, "hits": hits}


def _h_memory_add(rt: Runtime, args: dict) -> dict:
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


HANDLERS: dict[str, ToolHandler] = {
    # device (14) -- every one is recorded in the device history
    "screenshot": _reg(_h_screenshot, kind="device", content="image"),
    "tap": _reg(_h_tap, kind="device", binds=True),
    "longpress": _reg(_h_longpress, kind="device", binds=True),
    "swipe": _reg(_h_swipe, kind="device", binds=True),
    "type_text": _reg(_h_type_text, kind="device", binds=True),
    "paste_text": _reg(_h_paste_text, kind="device", binds=True),
    "press_key": _reg(_h_press_key, kind="device", binds=True),
    "press_button": _reg(_h_press_button, kind="device", binds=True),
    "scroll": _reg(_h_scroll, kind="device", binds=True),
    "path": _reg(_h_path, kind="device", binds=True),
    "circle": _reg(_h_circle, kind="device", binds=True),
    "device_info": _reg(_h_device_info, kind="device"),
    "calibrate": _reg(_h_calibrate, kind="device", binds=True),
    "wake": _reg(_h_wake, kind="device", binds=True),
    # local (14) -- pure Python, never recorded in the device history
    "history_show": _reg(_h_history_show),
    "intent_list": _reg(_h_intent_list),
    "intent_show": _reg(_h_intent_show),
    "intent_save": _reg(_h_intent_save),
    "intent_delete": _reg(_h_intent_delete),
    "intent_run": _reg(_h_intent_run),
    "intent_export": _reg(_h_intent_export),
    "intent_import": _reg(_h_intent_import),
    "device_status": _reg(_h_device_status),
    "stop": _reg(_h_stop),
    "link_status": _reg(_h_link_status),
    "video_status": _reg(_h_video_status),
    "memory_recall": _reg(_h_memory_recall),
    "memory_add": _reg(_h_memory_add),
}

# Derived classification -- no hand-maintained duplicate lists any more.
DEVICE_TOOLS = frozenset(n for n, h in HANDLERS.items() if h.kind == "device")
LOCAL_TOOLS = frozenset(n for n, h in HANDLERS.items() if h.kind == "local")
INPUT_TOOLS = frozenset(n for n, h in HANDLERS.items() if h.binds)
ASYNC_LOCAL_TOOLS = frozenset(
    n for n, h in HANDLERS.items()
    if h.kind == "local" and inspect.iscoroutinefunction(h.fn))

# `additionalProperties: False` means the optional argument MUST appear in the
# schema, otherwise a conforming MCP client would strip it. Inject it once the
# registry (and therefore INPUT_TOOLS) exists.
for _tool in TOOLS:
    if _tool["name"] in INPUT_TOOLS:
        _tool["inputSchema"]["properties"].update(_OBSERVATION_PROP)


def format_tool_content(data: dict, *, image: bool = False) -> list[dict]:
    """Shape a tools/call result into MCP content parts (architecture S-2).

    The protocol layer knows nothing about individual tool names: the registry
    flags image-bearing results with ``ToolHandler.content == "image"``. A new
    image tool therefore needs no edit in MCPServer.
    """
    if image:
        meta = {k: v for k, v in data.items() if k != "data"}
        return [{"type": "text", "text": json.dumps(meta, ensure_ascii=False)},
                {"type": "image", "data": data["data"],
                 "mimeType": "image/png"}]
    return [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]


class Runtime:
    def __init__(self) -> None:
        self.mock = C.TRANSPORT.lower() == "mock"
        self.frames = FrameSource(mock=self.mock)
        self.session: S.ReplyRouter | None = None
        self.pointer: Pointer | None = None
        self.actions: Actions | None = None
        self.scrcpy: ScrcpySession | None = None
        # L2/L3: stable-frame perception, exact UI bounds and the closed
        # observe->act->assert loop. Not MCP tools -- the 28-tool contract is
        # unchanged. Exposed through device_status + host.task_runner.
        self.screen: ScreenSource | None = None
        self.ui: UiHierarchy | None = None
        self.device_session: DeviceSession | None = None
        # P0-2: in-memory screenshot -> action binding (no I/O, no firmware).
        self.observations = ObservationStore()
        # MCP stdio readiness is deliberately independent of hardware startup.
        # `boot()` fills the fields above in a background task; until it
        # finishes these describe the degraded state honestly.
        self.ready = False
        self.start_error: str | None = None
        self.start_task: asyncio.Task | None = None

    async def start(self) -> None:
        # ResilientSession wraps the real link and auto-reconnects in a fresh
        # process after a drop; mock stays in-process for offline probes.
        self.session = await R.connect()
        # In mock mode there is no real cursor, so trust the calibration model.
        self.pointer = Pointer(self.session, None if self.mock else self.frames.read_pointer)
        # scrcpy is a CONTROL-ONLY clipboard channel now (video=false,
        # audio=false). No ffmpeg, no H.264 stream, no decoder. Frames come
        # from on-demand screencap via ScreenSource below; attaching it keeps
        # paste_text's SET_CLIPBOARD path (data only) working. start() is
        # non-blocking. Mock mode keeps a no-op session for offline probes.
        self.scrcpy = ScrcpySession(mock=self.mock,
                                    log_path=C.SCRCPY_LOG_FILE)
        self.scrcpy.start()
        self.frames.attach_scrcpy(self.scrcpy)
        self.actions = Actions(self.session, self.pointer, self.frames, self.scrcpy)
        # L2/L3 wiring. UiHierarchy is read-only (uiautomator dump + dumpsys
        # window); mock mode uses a deterministic synthetic tree. All input
        # still leaves as a BLE HID report through Actions.
        self.screen = ScreenSource(self.frames, self.scrcpy)
        self.ui = UiHierarchy(mock=self.mock)
        self.device_session = DeviceSession(
            self.call, self.observations, self.screen, self.ui,
            self._link_status)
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

    async def boot(self) -> None:
        """Initialize hardware OFF the MCP stdio path.

        Both reference projects keep the stdio handshake independent of the
        device: shenlan-ai's bridge reuses an already-running workbench and
        the upstream iPhone CLI connects on demand. A `ble` cold start can
        take 13-45 s (WinRT / HOGP takeover), so blocking `_amain()` on it
        made MCP clients report "initialize timed out". Worse, adb helpers
        that inherited stdin consumed the client's first JSON-RPC line while
        we waited. `initialize` / `tools/list` now answer in milliseconds and
        readiness is *reported* by device_status / link_status instead.
        """
        try:
            await self.start()
        except Exception as e:  # noqa: BLE071 - startup must never kill stdio
            self.start_error = f"{type(e).__name__}: {e}"
            _log(f"runtime startup failed: {self.start_error}")
        else:
            self.ready = True
            _log("runtime ready (link + video initialized in background)")

    async def call(self, name: str, args: dict, *, internal: bool = False) -> dict:
        """Dispatch one MCP tool through the HANDLERS registry (architecture S-1).

        `internal=True` is used by `intent_run` replay: a saved recipe is an
        explicit batch, not a blind action on a stale frame, so it does not
        have to carry an observation_id (the caller already reviewed it).
        """
        args = args or {}
        handler = HANDLERS.get(name)
        if handler is None:
            raise S.CommandError(f"unknown tool {name!r}")
        if handler.kind == "device":
            if self.actions is None:
                raise S.CommandError(
                    "device link is still starting; the MCP server is up but "
                    "hardware is not ready yet -- retry shortly or call "
                    "device_status/link_status "
                    f"({self.start_error or 'startup in progress'})")
        # P0-2: validate the binding BEFORE any HID report can leave the host.
        # A failed action does not consume the observation (the except path
        # skips the consume below), so the agent may retry the same frame.
        obs_id = args.get("observation_id")
        binding = handler.binds and not internal
        if binding:
            wh = self._current_resolution()
            self.observations.validate(obs_id, *(wh or (None, None)))
        try:
            out = handler.fn(self, args)
            data = await out if inspect.isawaitable(out) else out
        except KeyError as e:
            raise S.CommandError(f"{name}: missing argument {e}")
        resp = {"status": "ok", "data": data}
        if binding:
            self.observations.consume(obs_id, f"{name} applied")
        # Only device tools are recorded in history; local tools are pure
        # config reads/writes and never were in the history file.
        if handler.kind == "device":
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
            "startup": {
                "ready": self.ready,
                "phase": "ready" if self.ready else "initializing",
                "error": self.start_error,
            },
            "protocolVersion": C.PROTOCOL_VERSION,
            "serverName": C.SERVER_NAME,
            "serverVersion": C.SERVER_VERSION,
            "transport": C.TRANSPORT,
            "mock": self.mock,
            "link": self._link_status(),
            "video": video,
            "observation": self.observations.status(),
            "orchestration": {
                "layers": ["L1-link-guard", "L2-stable-frame+ui-bounds",
                           "L3-device-session", "L4-task-runner"],
                "entry": "python -m host.task_runner --plan FILE | --goal TEXT",
                "stableFrame": self.screen.status() if self.screen else None,
                "session": (self.device_session.status()
                            if self.device_session else None),
                "inputInjection": "BLE HID only (adb/scrcpy read-only)",
            },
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
        if sess is None:
            # Background boot has not reached R.connect() yet. Reporting
            # connected=true here would be a lie: getattr(None, "broken") is
            # None, which the legacy branch below treats as healthy.
            return {"transport": C.TRANSPORT, "connected": False,
                    "phase": "initializing", "ready": False,
                    "reconnects": 0, "error": self.start_error,
                    "note": "MCP stdio is live; device link is still starting"}
        if hasattr(sess, "link_state"):
            return sess.link_state()
        return {"transport": C.TRANSPORT, "connected": not getattr(sess, "broken", None),
                "reconnects": 0, "backend": "in-process", "note": "legacy session"}

    def _video_status(self) -> dict:
        st = self.scrcpy.status() if self.scrcpy is not None else {
            "enabled": False, "ready": False, "mock": self.mock,
            "phase": "initializing", "error": "scrcpy session not started"}
        # `video_status` is a legacy name kept for the 28-tool contract. It
        # now reports the on-demand capture policy + the control-only
        # clipboard channel, NEVER an ffmpeg/decoded-frame video pipeline.
        st["captureMode"] = C.FRAME_CAPTURE_MODE
        st["stableFrame"] = self.screen.status() if self.screen else None
        st["videoStream"] = False
        st["ffmpeg"] = None
        return st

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
        if self.start_task is not None and not self.start_task.done():
            self.start_task.cancel()
            try:
                await self.start_task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                _log(f"boot cancel: {type(e).__name__}: {e}")
        self.start_task = None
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
            # The upstream esp32agent CLI puts the observe->act->confirm loop
            # in initialize.instructions so an external MCP Agent gets the
            # contract even if it never reads docs/agent-rules.md. Handshake
            # must stay hardware-free: DG.instructions() is a pure string.
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": C.PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": C.SERVER_NAME, "version": C.SERVER_VERSION},
                "instructions": DG.instructions()}}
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
                # S-2: content shaping lives in format_tool_content(); the MCP
                # protocol layer no longer knows that "screenshot" carries an
                # image. The registry supplies the capability flag instead.
                handler = HANDLERS.get(name)
                content = format_tool_content(
                    resp["data"],
                    image=bool(handler and handler.content == "image"))
                return {"jsonrpc": "2.0", "id": mid, "result": {"content": content}}
            except Exception as e:
                # Keep content[0] byte-identical to the historical error text
                # (offline probes assert on it), and ADD a machine-readable
                # diagnosis so an external MCP Agent can follow `action`
                # instead of retrying blindly. link_status carries the same
                # classification for a board that is offline at rest.
                parts = [{"type": "text", "text": f"{type(e).__name__}: {e}"}]
                diag = DG.classify(str(e))
                if diag.get("code") not in ("ok", "unknown"):
                    parts.append({"type": "text", "text": json.dumps(
                        {"diagnosis": diag}, ensure_ascii=False)})
                return {"jsonrpc": "2.0", "id": mid, "result": {
                    "isError": True, "content": parts}}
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


def _read_utf8_line() -> bytes:
    """Read ONE stdio line as BYTES, then decode as UTF-8.

    Mirror of `_write_utf8()`: clients always send UTF-8, but `sys.stdin`
    decodes with the OS locale (cp1252 on Windows CI). A Chinese selector in
    an interactive step used to arrive mojibake and silently resolve to None.
    Never rely on the locale for the wire format.
    """
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        return buf.readline()
    return sys.stdin.readline().encode("utf-8", "replace")


def _log(msg: str) -> None:
    _write_utf8(sys.stderr, f"[androidagent] {msg}\n")


async def _amain() -> None:
    rt = Runtime()
    srv = MCPServer(rt)
    # MCP stdio MUST be answerable before any hardware work starts (see
    # Runtime.boot). Both the upstream iPhone CLI and shenlan-ai's bridge
    # separate the handshake from the device: readiness is a tool RESULT,
    # never a startup gate. Starting the read loop first also means the
    # daemon itself consumes the client's first line, so no adb child can
    # inherit stdin and swallow it.
    boot = asyncio.create_task(rt.boot())
    rt.start_task = boot
    _log(f"ready transport={C.TRANSPORT} tools={len(TOOLS)}")
    loop = asyncio.get_running_loop()
    try:
        while True:
            raw = await loop.run_in_executor(None, _read_utf8_line)
            if not raw:
                break
            line = raw.decode("utf-8", "replace").strip()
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
        if not boot.done():
            boot.cancel()
            try:
                await boot
            except asyncio.CancelledError:
                pass
        await rt.close()


def main() -> None:
    try:
        asyncio.run(_amain())
    except KeyboardInterrupt:
        pass
