#!/usr/bin/env python3
"""P1-enhanced (batch 2) offline contract probe -- no board, no phone, no ADB.

Covers the two remaining host-side items:

  1. scrcpy CONTROL-ONLY clipboard channel (host/scrcpy.py + frame_source.py).
     The H.264/ffmpeg video stream was removed; frames are on-demand
     screencap. FrameSource's legacy "prefer a fresh live frame" branch is
     still asserted as a pure guard (it now always falls back).
  2. Unicode input: SET_CLIPBOARD wire format + BLE HID Ctrl+V (paste_text)

Also re-checks the P0-9 boundary layer on the new path and the MCP tool
surface (28 tools). The SET_CLIPBOARD bytes asserted here were verified
against scrcpy v3.3.1 upstream source and on the real OPPO PHY110.

    python scripts/p1c-probe.py
"""
from __future__ import annotations

import asyncio
import json
import os
import struct
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# MUST precede importing host.*: config.py reads these at import time.
TMP_HOME = tempfile.mkdtemp(prefix="androidagent-p1c-")
os.environ["ANDROID_AGENT_TRANSPORT"] = "mock"
os.environ["ANDROID_AGENT_HOME"] = TMP_HOME
os.environ["ANDROID_AGENT_SCRCPY"] = "0"

from host import config as C          # noqa: E402
from host import daemon as D          # noqa: E402
from host import scrcpy as SC         # noqa: E402
from host import validate as V        # noqa: E402
from host.frame_source import Frame, FrameSource  # noqa: E402
from host.session import CommandError  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def ck(name: str, cond, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def close(self) -> None:
        pass


class FakeScrcpy:
    def __init__(self, frame=None) -> None:
        self.frame = frame

    def latest_frame(self, max_age=None):
        return self.frame


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


# --- config / protocol constants --------------------------------------------
def config_checks() -> None:
    ck("scrcpy version 3.3.1", C.SCRCPY_VERSION == "3.3.1")
    ck("max_size=0 keeps physical pixel coords", C.SCRCPY_MAX_SIZE == 0,
       str(C.SCRCPY_MAX_SIZE))
    ck("SET_CLIPBOARD type == 9", SC._SET_CLIPBOARD == 9)
    ck("clipboard cap == scrcpy MESSAGE_MAX_SIZE-14",
       C.SCRCPY_CLIPBOARD_MAX_BYTES == (1 << 18) - 14)
    ck("paste key ctrl+v", C.CLIPBOARD_PASTE_KEY == "ctrl+v")
    ck("key_combo accepts ctrl+v", V.key_combo("ctrl+v") == "ctrl+v")
    ck("power_on default off (wake is BLE HID's job)", C.SCRCPY_POWER_ON is False,
       str(C.SCRCPY_POWER_ON))
    ck("ffmpeg is NOT a runtime dependency (find_ffmpeg is a no-op shim)",
       SC.find_ffmpeg() is None)


# --- SET_CLIPBOARD wire format -----------------------------------------------
def clipboard_checks() -> None:
    s = SC.ScrcpySession(mock=False)
    s.enabled = True
    s._ready.set()
    fs = FakeSocket()
    s._control_sock = fs

    text = "中文测试 hello"
    raw = text.encode("utf-8")
    out = s.set_clipboard(text)
    ck("SET_CLIPBOARD sent once", len(fs.sent) == 1, str(len(fs.sent)))
    if not fs.sent:
        return
    msg = fs.sent[0]
    ck("SET_CLIPBOARD type byte == 9", msg[0] == 9, str(msg[0]))
    seq = struct.unpack(">Q", msg[1:9])[0]
    ck("SET_CLIPBOARD sequence > 0", seq > 0, str(seq))
    ck("SET_CLIPBOARD paste flag == 0 (no input injection)", msg[9] == 0,
       str(msg[9]))
    n = struct.unpack(">I", msg[10:14])[0]
    ck("SET_CLIPBOARD length == utf8 byte count", n == len(raw),
       f"{n} vs {len(raw)}")
    ck("SET_CLIPBOARD payload == utf8 text", msg[14:] == raw)
    ck("SET_CLIPBOARD total == 14 + payload", len(msg) == 14 + len(raw))
    ck("SET_CLIPBOARD preserves CJK", msg[14:].decode("utf-8") == text)
    ck("set_clipboard reports bytes + chars",
       out["bytes"] == len(raw) and out["chars"] == len(text), str(out))
    ck("set_clipboard reports paste=0", out["paste"] == 0)

    s.set_clipboard("again")
    seq2 = struct.unpack(">Q", fs.sent[1][1:9])[0]
    ck("SET_CLIPBOARD sequence increments", seq2 == seq + 1,
       f"{seq} -> {seq2}")

    big = "中" * (C.SCRCPY_CLIPBOARD_MAX_BYTES // 3 + 10)
    try:
        s.set_clipboard(big)
        ck("oversize clipboard rejected", False, "no error raised")
    except CommandError:
        ck("oversize clipboard rejected", True)

    s2 = SC.ScrcpySession(mock=False)
    s2.enabled = True
    s2._ready.set()
    try:
        s2.set_clipboard("x")
        ck("missing control socket rejected", False, "no error raised")
    except CommandError:
        ck("missing control socket rejected", True)

    ck("mock set_clipboard never touches a socket",
       SC.ScrcpySession(mock=True).set_clipboard("中文")["mock"] is True)


# --- FrameSource priority / coordinate safety --------------------------------
def frame_checks() -> None:
    mock_fs = FrameSource(mock=True)
    ck("mock frame source == mock", mock_fs.capture().source == "mock")
    ck("mock frame physical size",
       (mock_fs.capture().width, mock_fs.capture().height)
       == (C.SCREEN_W, C.SCREEN_H))

    real = FrameSource(mock=False)
    real._screencap_frame = lambda: Frame(
        b"screencap", C.SCREEN_W, C.SCREEN_H, 1.0, source="screencap")

    real.attach_scrcpy(FakeScrcpy((PNG, C.SCREEN_W, C.SCREEN_H, 123.0)))
    f = real.capture()
    ck("fresh scrcpy frame preferred over screencap",
       f.source == "scrcpy" and f.png == PNG, str(f.source))
    ck("scrcpy frame keeps physical size",
       (f.width, f.height) == (C.SCREEN_W, C.SCREEN_H))
    ck("scrcpy frame luma preserved", f.luma == 123.0, str(f.luma))
    ck("Frame.as_dict exposes source", f.as_dict()["source"] == "scrcpy")

    # A scaled frame would silently mis-aim taps: must fall back instead.
    real.attach_scrcpy(FakeScrcpy((PNG, 488, 1080, 50.0)))
    ck("mismatched resolution falls back to screencap",
       real.capture().source == "screencap")

    real.attach_scrcpy(FakeScrcpy(None))
    ck("no fresh frame falls back to screencap",
       real.capture().source == "screencap")

    real.attach_scrcpy(None)
    ck("detach restores screencap", real.capture().source == "screencap")


# --- MCP surface -------------------------------------------------------------
async def rpc(srv, mid: int, method: str, params=None):
    msg = {"jsonrpc": "2.0", "id": mid, "method": method}
    if params is not None:
        msg["params"] = params
    return await srv.handle(msg)


def text_of(resp) -> dict:
    return json.loads(resp["result"]["content"][0]["text"])


async def daemon_checks() -> None:
    rt = D.Runtime()
    await rt.start()
    srv = D.MCPServer(rt)

    names = [t["name"] for t in (await rpc(srv, 1, "tools/list"))["result"]["tools"]]
    ck("tools/list == 28", len(names) == 28, str(len(names)))
    ck("paste_text + video_status registered",
       {"paste_text", "video_status"}.issubset(set(names)))
    ck("DEVICE_TOOLS has paste_text", "paste_text" in D.DEVICE_TOOLS)
    ck("LOCAL_TOOLS has video_status", "video_status" in D.LOCAL_TOOLS)
    ck("CMD_MAP paste_text -> paste", D.CMD_MAP["paste_text"] == "paste")
    ck("build_request keeps Unicode text",
       D.build_request("paste_text", {"text": "中文"})["text"] == "中文")

    r = await rpc(srv, 2, "tools/call",
                  {"name": "paste_text", "arguments": {"text": "中文测试 hello"}})
    d = text_of(r)
    ck("paste_text no error", not r["result"].get("isError"), str(d))
    ck("paste_text chars == 10", d.get("chars") == len("中文测试 hello"), str(d))
    ck("paste_text ascii_only False for CJK", d.get("ascii_only") is False)
    ck("paste_text pasteKey ctrl+v", d.get("pasteKey") == "ctrl+v")
    ck("paste_text clipboard is mock in offline mode",
       d.get("clipboard", {}).get("mock") is True)
    ck("paste_text never injects paste", d.get("clipboard", {}).get("paste") == 0)
    ck("paste_text documents the method",
       "SET_CLIPBOARD" in d.get("method", ""), str(d.get("method")))

    # E6: a clipboard payload is length-prefixed binary, so LF/TAB/CR are
    # legitimate multi-line text (unlike a firmware `type` command line).
    mtext = "第一行\n第二行\t三"
    r = await rpc(srv, 3, "tools/call",
                  {"name": "paste_text", "arguments": {"text": mtext}})
    d = text_of(r) if not r["result"].get("isError") else {}
    ck("paste_text preserves multiline clipboard text",
       not r["result"].get("isError") and d.get("lines") == 2 and
       d.get("chars") == len(mtext), str(d)[:200])

    for i, (label, bad) in enumerate([
            ("NUL", "a\x00b"),
            ("empty", ""),
            ("overlong", "x" * (V.MAX_TEXT_LEN + 1))], 4):
        r = await rpc(srv, i, "tools/call",
                      {"name": "paste_text", "arguments": {"text": bad}})
        ck(f"paste_text rejects {label}", r["result"].get("isError") is True)

    r = await rpc(srv, 7, "tools/call",
                  {"name": "video_status", "arguments": {}})
    vs = text_of(r)
    ck("video_status no error", not r["result"].get("isError"), str(vs))
    ck("video_status mock", vs.get("mock") is True)
    ck("video_status reports NO H.264 video stream",
       vs.get("video") is False and vs.get("videoStream") is False)
    ck("video_status reports NO ffmpeg dependency", vs.get("ffmpeg") is None)
    ck("video_status exposes the on-demand capture mode",
       vs.get("mode") == C.FRAME_CAPTURE_MODE
       and vs.get("captureMode") == C.FRAME_CAPTURE_MODE, str(vs.get("mode")))
    ck("video_status cleanup=false (jar kept)", vs.get("cleanup") is False)
    ck("video_status maxSize=0", vs.get("maxSize") == 0)

    r = await rpc(srv, 8, "tools/call",
                  {"name": "screenshot", "arguments": {}})
    meta = text_of(r)
    ck("screenshot meta exposes source", meta.get("source") == "mock", str(meta))

    r = await rpc(srv, 9, "tools/call",
                  {"name": "type_text", "arguments": {"text": "中文"}})
    ck("type_text still ASCII-only", r["result"].get("isError") is True)
    ck("type_text points at paste_text",
       "paste_text" in r["result"]["content"][0]["text"])

    await rt.close()


def main() -> int:
    config_checks()
    clipboard_checks()
    frame_checks()
    asyncio.run(daemon_checks())
    passed = sum(1 for _, ok, _ in CHECKS if ok)
    for name, ok, detail in CHECKS:
        line = ("  PASS  " if ok else "  FAIL  ") + name
        if detail and not ok:
            line += f"  [{detail}]"
        print(line)
    print(f"\n{passed}/{len(CHECKS)} P1-enhanced batch-2 assertions passed")
    return 0 if passed == len(CHECKS) else 1


if __name__ == "__main__":
    sys.exit(main())
