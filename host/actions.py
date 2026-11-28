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
    def __init__(self, session: ReplyRouter, pointer, frames: FrameSource) -> None:
        self.session = session
        self.pointer = pointer
        self.frames = frames

    async def _cmd(self, line: str) -> Any:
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
                "mock": f.mock}

    async def device_info(self) -> dict:
        info = self._json((await self._cmd("info")).text)
        diag = self._json((await self._cmd("diag")).text)
        return {"cmd": "ok", "hid": "paired", "video": "live",
                "fw": info.get("fw"), "board": info.get("board"),
                "diag": diag, "status": dict(self.session.status),
                "transport": C.TRANSPORT}

    # --- pointer actions -----------------------------------------------------
    async def tap(self, x: float, y: float, count: int = 1,
                  aim: bool = False) -> dict:
        rep = await self.pointer.move_to(x, y)
        if aim:
            rep = await self.pointer.aim_and_correct(rep)
        n = max(1, min(5, int(count or 1)))
        for _ in range(n):
            await self._cmd("click")
        self.frames.wait_settled()
        landed = rep.observed or rep.predicted
        return {"changed": True, "target": [x, y],
                "landed": [round(v, 2) for v in landed],
                "hid": list(rep.hid), "error_px": rep.error_px,
                "aim": bool(aim), "nudged": rep.nudged, "count": n}

    async def longpress(self, x: float, y: float, ms: int = 1500) -> dict:
        await self.pointer.move_to(x, y)
        duration = max(1, min(60000, int(ms or 1500)))
        await self._cmd(f"press_for {duration}")
        self.frames.wait_settled()
        return {"changed": True, "target": [x, y], "ms": duration}

    async def swipe(self, x1: float, y1: float,
                    x2: float, y2: float) -> dict:
        await self.pointer.move_to(x1, y1)
        dx, dy = delta_px_to_hid(x2 - x1, y2 - y1)
        await self._cmd("press")
        await self._cmd(f"move {dx} {dy} {C.DEFAULT_SPEED}")
        await self._cmd("release")
        self.frames.wait_settled()
        return {"changed": True, "from": [x1, y1], "to": [x2, y2],
                "hid": [dx, dy], "speed": C.DEFAULT_SPEED}

    async def scroll(self, x: float, y: float, amount: int) -> dict:
        await self.pointer.move_to(x, y)
        v = max(-127, min(127, int(amount or 0)))
        await self._cmd(f"scroll {v} 0")
        self.frames.wait_settled()
        return {"changed": True, "target": [x, y], "amount": v}

    # --- keyboard ------------------------------------------------------------
    async def type_text(self, text: str) -> dict:
        clean = "".join(ch for ch in str(text) if 32 <= ord(ch) < 127)
        if not clean:
            raise CommandError("type_text: no printable ASCII in input (HID keyboard is ASCII-only)")
        sent = 0
        for i in range(0, len(clean), C.TYPE_CHUNK):
            chunk = clean[i:i + C.TYPE_CHUNK]
            if not chunk:
                break
            await self._cmd(f"type {chunk}")
            sent += len(chunk)
        self.frames.wait_settled()
        return {"changed": True, "typed": sent, "ascii_only": True,
                "dropped": len(str(text)) - sent}

    async def press_key(self, combo: str) -> dict:
        key = str(combo).strip().lower()
        if not key:
            raise CommandError("press_key: empty combo")
        await self._cmd(f"key {key}")
        self.frames.wait_settled()
        return {"changed": True, "key": key}

    async def press_button(self, name: str) -> dict:
        key = str(name).strip().upper().replace("-", "_").replace(" ", "_")
        cmd = BUTTONS.get(key)
        if not cmd:
            raise CommandError(
                f"press_button: unknown {name!r}; expected one of {sorted(BUTTONS)}")
        await self._cmd(cmd)
        self.frames.wait_settled()
        return {"changed": True, "button": key, "firmwareCommand": cmd}

    # --- device state --------------------------------------------------------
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
                "note": "full recalibration: scripts/calibrate-focus.py"}
