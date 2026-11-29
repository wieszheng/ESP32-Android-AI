"""Read-only ADB on-demand frame capture + pointer reading.

ADB is used *only* to look at the phone: `exec-out screencap -p` on demand and
`dumpsys input` for hoveringPointers. No `adb shell input` is ever issued --
every action goes out as a BLE HID report from the ESP32 (see actions.py).

The permanent scrcpy H.264 / ffmpeg video stream was REMOVED (2026-11-29).
`ScreenSource.capture_stable()` now drives a short burst of `capture()` calls
and returns the last frame once the UI settles. ScrcpySession attached here is
a CONTROL-ONLY clipboard channel: `latest_frame()` intentionally returns None,
so this path always falls back to on-demand screencap. The legacy "prefer a
fresh live frame" branch is kept as a pure, testable guard (p1c-probe) and as
a safe hook should a stream ever be reintroduced.
"""
from __future__ import annotations

import base64
import io
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw

from . import config as C

# From scripts/calibrate.py: the cursor lives in Gesture Monitor's
# hoveringPointers, not in screencap (the cursor is a separate Sprite layer).
HOVER = re.compile(r"hoveringPointers=\[([^\]]*)\]")
AT = re.compile(r"MOUSE\)\s*at\s*\(([-\d.]+),\s*([-\d.]+)\)")


@dataclass
class Frame:
    png: bytes
    width: int
    height: int
    luma: float
    mock: bool = False
    source: str = "screencap"   # screencap | scrcpy | mock

    def b64(self) -> str:
        return base64.b64encode(self.png).decode("ascii")

    def as_dict(self) -> dict:
        return {"format": "png", "data": self.b64(),
                "width": self.width, "height": self.height,
                "meanLuma": self.luma, "mock": self.mock,
                "source": self.source}


class FrameSource:
    def __init__(self, adb: Path | str = C.ADB, mock: bool = False):
        self.adb = str(adb)
        self.mock = mock
        self.scrcpy = None

    def attach_scrcpy(self, session) -> None:
        """Attach the control-only clipboard session (host/scrcpy.py).

        Kept for paste_text plumbing and the legacy live-frame guard. The
        runtime no longer produces live frames: `latest_frame()` returns None,
        so `capture()` always uses on-demand `screencap`.
        """
        self.scrcpy = session

    def _run(self, args: list[str], timeout: float = 45) -> subprocess.CompletedProcess:
        # Never inherit the daemon's MCP stdio stdin (see AGENTS.md section 9).
        return subprocess.run([self.adb, *args], capture_output=True,
                              timeout=timeout, check=False,
                              stdin=subprocess.DEVNULL)

    def capture(self) -> Frame:
        if self.mock:
            return self._mock_frame()
        if self.scrcpy is not None:
            live = self.scrcpy.latest_frame()
            if live is not None:
                png, w, h, luma = live
                # Coordinates must stay in physical pixel space (see
                # host/scrcpy.py: max_size=0 + defensive resize).
                if (w, h) == (C.SCREEN_W, C.SCREEN_H):
                    return Frame(png, w, h, luma, source="scrcpy")
        return self._screencap_frame()

    def _screencap_frame(self) -> Frame:
        r = self._run(["exec-out", "screencap", "-p"])
        if r.returncode != 0 or not r.stdout.startswith(b"\x89PNG"):
            raise RuntimeError(
                f"screencap failed (rc={r.returncode}): {r.stderr[:200]!r}")
        im = Image.open(io.BytesIO(r.stdout)).convert("RGB")
        return Frame(r.stdout, im.width, im.height, self._mean_luma(im))

    def _mock_frame(self) -> Frame:
        """A deterministic light UI used by the offline MCP contract probe."""
        im = Image.new("RGB", (C.SCREEN_W, C.SCREEN_H), (240, 243, 248))
        d = ImageDraw.Draw(im)
        d.rectangle((0, 0, C.SCREEN_W, 84), fill=(52, 62, 78))
        d.text((28, 30), "androidagent mock screen", fill=(255, 255, 255))
        for i, color in enumerate(((255, 255, 255), (226, 235, 250), (214, 240, 226))):
            y = 140 + i * 260
            d.rounded_rectangle((60, y, C.SCREEN_W - 60, y + 200),
                                radius=18, fill=color, outline=(200, 206, 216))
            d.text((90, y + 30), f"card {i + 1}", fill=(40, 48, 60))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return Frame(buf.getvalue(), im.width, im.height,
                     self._mean_luma(im), mock=True, source="mock")

    @staticmethod
    def _mean_luma(im: Image.Image) -> float:
        g = im.convert("L")
        g.thumbnail((64, 64))
        px = list(g.getdata())
        return round(sum(px) / max(1, len(px)), 2)

    def read_pointer(self) -> tuple[float, float] | None:
        """Live cursor from `dumpsys input` (0.001 px precision)."""
        if self.mock:
            return (0.0, 0.0)
        r = self._run(["shell", "dumpsys", "input"], timeout=20)
        text = r.stdout.decode("utf-8", "replace")
        for block in HOVER.findall(text):
            m = AT.search(block)
            if m:
                return (float(m.group(1)), float(m.group(2)))
        return None

    @staticmethod
    def wait_settled(seconds: float = C.ACTION_SETTLE_S) -> None:
        time.sleep(seconds)

    @staticmethod
    def looks_off(frame: Frame) -> bool:
        """AOD / screen-off frames are near-black; agent-rules says call wake."""
        return frame.luma < 12.0
