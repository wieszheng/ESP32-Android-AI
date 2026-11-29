"""MCP action layer: screenshot pixels -> firmware command DSL -> BLE HID.

Command names come straight from docs/protocol.md and firmware/src/command.cpp.
Verified key strategy (docs/p0-6-key-matrix.csv): HOME->homescreen,
BACK->back, RECENTS/APP_SWITCH->recents (Alt+Tab, NOT Consumer Control),
VOLUP/VOLDN->volup/voldn. `key esc` is NOT a back substitute.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from . import config as C
from . import validate as V
from . import calibration_health as CH
from . import strokes as ST
from .frame_source import FrameSource
from .pointer import delta_px_to_hid
from .session import CommandError, ReplyRouter

BUTTONS = {
    "HOME": "homescreen",
    "BACK": "back",
    "RECENTS": "recents",
    "APP_SWITCH": "recents",
    "VOLUP": "volup",
    "VOLDOWN": "voldn",
    "VOLDN": "voldn",
    "MUTE": "mute",
    "PLAYPAUSE": "playpause",
}


class Actions:
    def __init__(self, session: ReplyRouter, pointer, frames: FrameSource,
                 scrcpy=None) -> None:
        self.session = session
        self.pointer = pointer
        self.frames = frames
        self.scrcpy = scrcpy
        # E8: one read-only adb probe per runtime, reused by device_info and
        # calibrate. Mock mode never touches adb and never writes a baseline.
        self._cal_probe: dict | None = None
        self._cal_probe_done = False

    def _calibration_health(self, k_measured: float | None = None) -> dict:
        if not self._cal_probe_done:
            self._cal_probe_done = True
            if not self.frames.mock:
                self._cal_probe = CH.probe_device()
        return CH.assess(k_measured=k_measured, probe=self._cal_probe,
                        ensure_baseline=not self.frames.mock)

    async def _cmd(self, line: str) -> Any:
        # P0-9: every generated command passes the same length/control-char
        # guard before it can reach the firmware's 256-byte line buffer.
        V.firmware_line(line)
        return (await self.session.command(line)).require_ok()

    @staticmethod
    def _json(text: str) -> dict:
        try:
            obj = json.loads(text)
            return obj if isinstance(obj, dict) else {"raw": obj}
        except Exception:
            return {"raw": text}

    # --- eyes ----------------------------------------------------------------
    async def screenshot(self, wait: bool = True) -> dict:
        if wait:
            FrameSource.wait_settled()
        f = self.frames.capture()
        return {"format": "png", "data": f.b64(),
                "width": f.width, "height": f.height,
                "meanLuma": f.luma, "screenOff": FrameSource.looks_off(f),
                "mock": f.mock, "source": f.source}

    async def device_info(self) -> dict:
        info = self._json((await self._cmd("info")).text)
        diag = self._json((await self._cmd("diag")).text)
        return {"cmd": "ok", "hid": "paired",
                "video": C.FRAME_CAPTURE_MODE,  # on-demand, no live H.264 stream
                "fw": info.get("fw"), "board": info.get("board"),
                "diag": diag, "status": dict(self.session.status),
                "transport": C.TRANSPORT,
                "calibration": self._calibration_health()}

    # --- pointer actions -----------------------------------------------------
    async def tap(self, x: float, y: float, count: int = 1,
                  aim: bool = False) -> dict:
        x, y = V.point(x, y)
        n = V.integer(count or 1, "count", 1, 5)
        rep = await self.pointer.move_to(x, y)
        if aim:
            rep = await self.pointer.aim_and_correct(rep)
        for _ in range(n):
            await self._cmd("click")
        self.frames.wait_settled()
        landed = rep.observed or rep.predicted
        return {"changed": True, "target": [x, y],
                "landed": [round(v, 2) for v in landed],
                "hid": list(rep.hid), "error_px": rep.error_px,
                "aim": bool(aim), "nudged": rep.nudged, "count": n}

    async def longpress(self, x: float, y: float, ms: int = 1500) -> dict:
        x, y = V.point(x, y)
        duration = V.integer(ms or 1500, "ms", 1, 60000)
        await self.pointer.move_to(x, y)
        await self._cmd(f"press_for {duration}")
        self.frames.wait_settled()
        return {"changed": True, "target": [x, y], "ms": duration}

    async def swipe(self, x1: float, y1: float,
                    x2: float, y2: float) -> dict:
        x1, y1 = V.point(x1, y1)
        x2, y2 = V.point(x2, y2)
        await self.pointer.move_to(x1, y1)
        dx, dy = delta_px_to_hid(x2 - x1, y2 - y1)
        await self._cmd("press")
        await self._cmd(f"move {dx} {dy} {C.DEFAULT_SPEED}")
        await self._cmd("release")
        self.frames.wait_settled()
        return {"changed": True, "from": [x1, y1], "to": [x2, y2],
                "hid": [dx, dy], "speed": C.DEFAULT_SPEED}

    async def scroll(self, x: float, y: float, amount: int,
                     pan: int = 0) -> dict:
        """Vertical wheel (lines) + horizontal AC Pan, both -127..127.

        The firmware `scroll V H` command has always accepted two arguments
        (5-byte mouse report = buttons/dx/dy/wheel/pan); only the host layer
        used to hard-code H=0. Positive amount = down, positive pan = right.
        """
        x, y = V.point(x, y)
        v = V.integer(amount or 0, "amount", -127, 127)
        h = V.integer(pan or 0, "pan", -127, 127)
        await self.pointer.move_to(x, y)
        await self._cmd(f"scroll {v} {h}")
        self.frames.wait_settled()
        return {"changed": True, "target": [x, y],
                "amount": v, "pan": h, "axes": "wheel(lines) + AC Pan"}

    # --- continuous strokes (upstream Actor `path` / `circle`) ---------------
    async def _stroke(self, points_px, step: int,
                      extra: dict | None = None) -> dict:
        """Discretise a pixel polyline into press + N atomic move + release.

        The button is released in `finally`: a failing `move` must never leave
        the phone thinking the mouse is still held down. A lost BLE link makes
        the firmware release all HID state (P0-8), so a failing `release`
        command is swallowed instead of masking the original error.
        """
        pts = V.clamp_points(points_px)     # circle has 37 nodes, no 2-20 cap
        st = ST.check_step(step)
        moves, reports = ST.path_moves(pts, st)
        await self.pointer.move_to(pts[0][0], pts[0][1])
        await self._cmd("press")
        try:
            for dx, dy in moves:
                await self._cmd(f"move {dx} {dy} {st}")
        finally:
            try:
                await self._cmd("release")
            except Exception:
                pass
        self.frames.wait_settled()
        out = {"changed": True, "segments": len(moves), "reports": reports,
               "step": st, "samplePoints": len(pts),
               "method": "BLE HID press + N atomic move + release"}
        if extra:
            out.update(extra)
        return out

    async def path(self, points, step=C.DEFAULT_SPEED) -> dict:
        """Draw one continuous stroke through 2-20 pixel points."""
        pts = V.stroke_points(points)
        st = V.stroke_step(step)
        return await self._stroke(
            pts, st,
            {"points": [[round(x, 1), round(y, 1)] for x, y in pts]})

    async def circle(self, cx, cy, r, segments=None,
                     step=C.DEFAULT_SPEED) -> dict:
        """Draw a circle of pixel radius r around (cx, cy)."""
        x, y, radius, n = V.circle_args(cx, cy, r, segments)
        st = V.stroke_step(step)
        pts = ST.circle_points(x, y, radius, n)
        return await self._stroke(
            pts, st, {"cx": round(x, 2), "cy": round(y, 2),
                      "r": round(radius, 2), "segments": n})

    # --- keyboard ------------------------------------------------------------
    async def type_text(self, text: str) -> dict:
        raw = V.text_safety(text)
        clean = "".join(ch for ch in raw if 32 <= ord(ch) < 127)
        if not clean:
            raise CommandError(
                "type_text: no printable ASCII in input; Chinese needs paste_text "
                "(HID keyboard is ASCII-only)")
        sent = 0
        for i in range(0, len(clean), C.TYPE_CHUNK):
            chunk = clean[i:i + C.TYPE_CHUNK]
            if not chunk:
                break
            await self._cmd(f"type {chunk}")
            sent += len(chunk)
        self.frames.wait_settled()
        return {"changed": True, "typed": sent, "ascii_only": True,
                "dropped": len(raw) - sent}

    async def paste_text(self, text: str) -> dict:
        """Unicode / Chinese input via clipboard DATA + BLE HID Ctrl+V.

        The HID keyboard can only emit ASCII. scrcpy's SET_CLIPBOARD writes
        the text to the phone clipboard (no input event is injected); the
        paste itself is a normal BLE HID key combo, so the phone still sees a
        genuine HID keyboard. See host/scrcpy.py.
        """
        raw = V.clipboard_text(text)
        if not raw:
            raise CommandError("paste_text: empty text")
        if self.scrcpy is not None:
            clip = self.scrcpy.set_clipboard(raw)
        else:
            clip = {"mock": True, "clipboard": "set",
                    "bytes": len(raw.encode("utf-8")), "chars": len(raw),
                    "paste": 0, "pasteKey": C.CLIPBOARD_PASTE_KEY}
        key = V.key_combo(C.CLIPBOARD_PASTE_KEY)
        await self._cmd(f"key {key}")
        self.frames.wait_settled()
        return {"changed": True, "chars": len(raw),
                "lines": raw.count("\n") + 1,
                "ascii_only": all(32 <= ord(ch) < 127 for ch in raw),
                "clipboard": clip, "pasteKey": key,
                "method": "SET_CLIPBOARD (data only) + BLE HID Ctrl+V"}

    async def press_key(self, combo: str) -> dict:
        key = V.key_combo(combo)
        await self._cmd(f"key {key}")
        self.frames.wait_settled()
        return {"changed": True, "key": key}

    async def press_button(self, name: str) -> dict:
        safe = V.token(name, "button")
        key = safe.upper().replace("-", "_").replace(" ", "_")
        cmd = BUTTONS.get(key)
        if not cmd:
            raise CommandError(
                f"press_button: unknown {name!r}; expected one of {sorted(BUTTONS)}")
        await self._cmd(cmd)
        self.frames.wait_settled()
        return {"changed": True, "button": key, "firmwareCommand": cmd}

    # --- device state --------------------------------------------------------
    async def emergency_release(self) -> dict:
        """P0-3 explicit stop: release every held HID key / mouse button.

        Firmware `reset` does `holdUntil = 0; ble_hid_release_all()` -- it
        emits RELEASE state only, never a press / click / key event, so a stop
        cannot inject input. The same release happens automatically on a link
        drop (P0-8); this is the human-triggered entry point used by `stop`.
        """
        reply = await self._cmd("reset")
        return {"released": True, "firmwareCommand": "reset",
                "reply": reply.text}

    async def wake(self) -> dict:
        await self._cmd("wake")
        FrameSource.wait_settled(C.WAKE_SETTLE_S)
        return {"changed": True, "woke": True,
                "settle_ms": int(C.WAKE_SETTLE_S * 1000),
                "note": "REL_X +1/-1 net-zero twin reports; no click/navigation"}

    async def calibrate(self) -> dict:
        """Quick in-session sanity check of k; full recalibration is a script."""
        n = 200
        await self._cmd("home")
        await self._cmd(f"move {n} 0 {C.DEFAULT_SPEED}")
        if self.frames.mock:
            observed = (n * C.PIXELS_PER_HID_UNIT + C.INTERCEPT_PX, 0.0)
        else:
            observed = await asyncio.to_thread(self.frames.read_pointer)
        if not observed:
            raise CommandError("calibrate: hoveringPointers not readable (is HOGP connected?)")
        k_measured = observed[0] / n
        delta = k_measured - C.PIXELS_PER_HID_UNIT
        await self._cmd("home")
        return {"k_config": C.PIXELS_PER_HID_UNIT,
                "k_measured": round(k_measured, 5),
                "delta": round(delta, 5), "ok": abs(delta) < 0.05,
                "observed": [round(v, 3) for v in observed],
                "health": self._calibration_health(k_measured),
                "note": "full recalibration: scripts/calibrate-focus.py"}
