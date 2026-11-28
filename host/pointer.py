"""Home-to-Target math for the relative BLE HID mouse.

The board is a *relative* mouse: the only reproducible way to reach a known
screen pixel is `home` (slam to 0,0) then `move N` HID units. P0 measured

    d(px) = 2.03973 * N - 0.877      (SPEED=2, ColorOS 16, docs/calibration.md)

Everything above the Pointer class is pure math so the offline probe can
assert it without a phone or a board.
"""
from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, asdict
from typing import Callable

from . import config as C


def _finite(v, name: str) -> float:
    """P0-9: NaN/Inf must never reach round()/int() (they raise or wrap)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{name}: expected a number, got {v!r}")
    if not math.isfinite(f):
        raise ValueError(f"{name}: must be finite (got {v!r})")
    return f


def clamp_hid(nx: int, ny: int) -> tuple[int, int]:
    """Keep a move inside Span{W:530,H:1166} (one screenful of HID units)."""
    return (max(-C.SPAN_W, min(C.SPAN_W, int(_finite(nx, "nx")))),
            max(-C.SPAN_H, min(C.SPAN_H, int(_finite(ny, "ny")))))


def clamp_px(x: float, y: float) -> tuple[float, float]:
    return (max(0.0, min(float(C.SCREEN_W) - 1, _finite(x, "x"))),
            max(0.0, min(float(C.SCREEN_H) - 1, _finite(y, "y"))))


def px_to_hid(x: float, y: float) -> tuple[int, int]:
    """Absolute target pixel -> HID units from (0,0). Inverts d = k*N + b."""
    nx = round((_finite(x, "x") - C.INTERCEPT_PX) / C.PIXELS_PER_HID_UNIT)
    ny = round((_finite(y, "y") - C.INTERCEPT_PX) / C.PIXELS_PER_HID_UNIT)
    return clamp_hid(nx, ny)


def hid_to_px(nx: int, ny: int) -> tuple[float, float]:
    """Predicted landing pixel for a move of N HID units."""
    return (C.PIXELS_PER_HID_UNIT * nx + C.INTERCEPT_PX,
            C.PIXELS_PER_HID_UNIT * ny + C.INTERCEPT_PX)


def delta_px_to_hid(dx: float, dy: float) -> tuple[int, int]:
    """Relative pixel delta -> HID units (no intercept; used by swipe/aim)."""
    return clamp_hid(round(float(dx) / C.PIXELS_PER_HID_UNIT),
                     round(float(dy) / C.PIXELS_PER_HID_UNIT))


@dataclass
class AimReport:
    target: tuple[float, float]
    hid: tuple[int, int]
    predicted: tuple[float, float]
    observed: tuple[float, float] | None = None
    error_px: float | None = None
    nudged: bool = False

    def as_dict(self) -> dict:
        d = asdict(self)
        d["target"] = list(self.target)
        d["hid"] = list(self.hid)
        d["predicted"] = [round(v, 3) for v in self.predicted]
        if self.observed:
            d["observed"] = [round(v, 3) for v in self.observed]
        if self.error_px is not None:
            d["error_px"] = round(self.error_px, 3)
        return d


class Pointer:
    """Turns screenshot pixel coordinates into firmware `home` / `move` calls.

    `read_pointer` is a synchronous callable returning the live cursor from
    `dumpsys input` hoveringPointers, or None. It is optional: in mock mode we
    just trust the calibration model.
    """

    def __init__(self, session, read_pointer: Callable[[], tuple[float, float] | None] | None = None):
        self.session = session
        self.read_pointer = read_pointer
        self.last_landed: tuple[float, float] | None = None

    async def home(self) -> None:
        await self.session.command("home")
        self.last_landed = (0.0, 0.0)

    async def move_to(self, x: float, y: float,
                      speed: int = C.DEFAULT_SPEED) -> AimReport:
        x, y = clamp_px(x, y)
        await self.home()
        nx, ny = px_to_hid(x, y)
        await self.session.command(f"move {nx} {ny} {speed}")
        predicted = hid_to_px(nx, ny)
        rep = AimReport((x, y), (nx, ny), predicted)
        observed = await self._observe()
        if observed:
            rep.observed = observed
            rep.error_px = ((observed[0] - x) ** 2 + (observed[1] - y) ** 2) ** 0.5
            self.last_landed = observed
        else:
            self.last_landed = predicted
        return rep

    async def nudge(self, dx: float, dy: float,
                    speed: int = C.DEFAULT_SPEED) -> tuple[int, int]:
        nx, ny = delta_px_to_hid(dx, dy)
        if nx or ny:
            await self.session.command(f"move {nx} {ny} {speed}")
            if self.last_landed:
                px, py = hid_to_px(nx, ny)
                self.last_landed = (self.last_landed[0] + px - C.INTERCEPT_PX,
                                   self.last_landed[1] + py - C.INTERCEPT_PX)
        return nx, ny

    async def aim_and_correct(self, rep: AimReport) -> AimReport:
        """Second-pass correction for small targets (`aim: true`)."""
        if rep.observed and rep.error_px and rep.error_px > C.AIM_TOLERANCE_PX:
            dx = rep.target[0] - rep.observed[0]
            dy = rep.target[1] - rep.observed[1]
            nx, ny = await self.nudge(dx, dy)
            if nx or ny:
                rep.nudged = True
                observed = await self._observe()
                rep.observed = observed or rep.observed
                if observed:
                    rep.error_px = ((observed[0] - rep.target[0]) ** 2 +
                                    (observed[1] - rep.target[1]) ** 2) ** 0.5
                    self.last_landed = observed
        return rep

    async def _observe(self) -> tuple[float, float] | None:
        if not self.read_pointer:
            return None
        try:
            return await asyncio.to_thread(self.read_pointer)
        except Exception:
            return None
