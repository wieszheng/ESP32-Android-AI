"""L2: consume the scrcpy *stream* and return a frame only when the UI is still.

Why this exists (2026-11-29 first real-device task):
  * `ScrcpySession.latest_frame()` was the only consumer of the 30 fps H.264
    stream. It keeps ONE frame, so `screenshot` is a snapshot of an arbitrary
    instant -- frequently an animation mid-frame (the "008 swipe transition"
    misjudgement) or a dim/brightness transition.
  * `FrameSource.wait_settled()` was a flat 0.18 s sleep, far shorter than a
    Launcher animation (300-500 ms). No evidence of stillness was collected.

`ScreenSource` reads the short fingerprint ring kept by ScrcpySession and
waits for N consecutive frames whose mean absolute grey delta is below a
threshold. It never blocks forever: on timeout it returns the newest frame
with `stable=False` plus diagnostics, so the caller can decide. `screencap`
remains the fallback when no live frame is available, and its frames are fed
back into the same history.

Pure host side. Mock/offline callers can inject a `history` provider and a
`clock`/`sleep` pair, so the whole policy is assertable without adb or BLE.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from . import config as C
from .frame_source import Frame, FrameSource


@dataclass
class StableFrame:
    frame: Frame
    stable: bool
    reason: str
    mean_delta: float = 0.0
    samples: int = 0
    waited_s: float = 0.0

    def as_dict(self) -> dict:
        d = self.frame.as_dict()
        d.update({"stable": self.stable, "stabilityReason": self.reason,
                  "meanFrameDelta": round(self.mean_delta, 3),
                  "frameSamples": self.samples,
                  "settledSeconds": round(self.waited_s, 3)})
        return d


def mean_abs_delta(a: bytes, b: bytes) -> float:
    """Mean absolute 8-bit grey difference between two fingerprints.

    Match lengths defensively: a decoder resize or a corrupt frame can change
    the thumbnail size, in which case we conservatively report a large delta
    (never claim stability on incomparable frames).
    """
    if not a or not b or len(a) != len(b):
        return 255.0
    # sum over zip is C-level enough for 64x64 = 4096 bytes; no numpy.
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def is_stable(history: list[dict], *, count: int, threshold: float) -> tuple[bool, float]:
    """True when the last `count` consecutive frame deltas are all < threshold."""
    if len(history) < count:
        return False, 255.0
    tail = history[-count:]
    diffs = [mean_abs_delta(tail[i - 1]["fingerprint"],
                            tail[i]["fingerprint"])
             for i in range(1, len(tail))]
    worst = max(diffs) if diffs else 255.0
    return all(d < threshold for d in diffs), worst


class ScreenSource:
    """Stable-frame facade over FrameSource + ScrcpySession."""

    def __init__(self, frames: FrameSource, scrcpy: Any = None, *,
                 history: Optional[Callable[[], list[dict]]] = None,
                 count: int = C.STABLE_FRAME_COUNT,
                 threshold: float = C.STABLE_FRAME_DIFF,
                 timeout_s: float = C.STABLE_FRAME_TIMEOUT_S,
                 poll_s: float = C.STABLE_POLL_S,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.frames = frames
        self.scrcpy = scrcpy
        self._history = history or (
            (lambda: scrcpy.frame_history()) if scrcpy is not None
            else (lambda: []))
        self.count = count
        self.threshold = threshold
        self.timeout_s = timeout_s
        self.poll_s = poll_s
        self._clock = clock
        self._sleep = sleep

    async def wait_stable(self, timeout_s: float | None = None
                          ) -> tuple[bool, str, float, int, float]:
        """Poll the frame ring until the UI stops changing.

        Returns (stable, reason, mean_delta, samples, waited_s). A fresh
        action should also invalidate the ring's usefulness: call
        `mark_action()` right after dispatching an input so a stale pre-action
        steady state cannot be mistaken for the post-action one.
        """
        limit = timeout_s if timeout_s is not None else self.timeout_s
        started = self._clock()
        last_delta, samples = 255.0, 0
        while True:
            hist = self._history()
            samples = len(hist)
            ok, last_delta = is_stable(hist, count=self.count,
                                       threshold=self.threshold)
            if ok:
                return True, "stable", last_delta, samples, self._clock() - started
            if samples == 0:
                # No live stream (mock / scrcpy down / screencap fallback).
                # Still honour a short fixed settle instead of busy-looping.
                if self._clock() - started >= min(limit, C.ACTION_SETTLE_S):
                    return (False, "no-frame-history", last_delta, samples,
                            self._clock() - started)
            elif self._clock() - started >= limit:
                return (False, "timeout", last_delta, samples,
                        self._clock() - started)
            await self._sleep(self.poll_s)

    def mark_action(self) -> None:
        """Drop the pre-action steady window so the next capture is honest."""
        if self.scrcpy is not None and hasattr(self.scrcpy, "clear_history"):
            self.scrcpy.clear_history()

    async def capture_stable(self, *, wait: bool = True) -> StableFrame:
        """Wait for stillness, then capture in the physical pixel domain."""
        if wait:
            stable, reason, delta, samples, waited = await self.wait_stable()
        else:
            stable, reason, delta, samples, waited = False, "wait-disabled", 255.0, 0, 0.0
        f = self.frames.capture()
        if (f.source != "scrcpy" and not f.mock
                and self.scrcpy is not None):
            # Feed the fallback frame into the same ring so consecutive
            # screencap captures can also be compared.
            if hasattr(self.scrcpy, "record_frame"):
                self.scrcpy.record_frame(f.png, f.width, f.height, f.luma)
        return StableFrame(f, stable, reason, delta, samples, waited)

    def status(self) -> dict:
        hist = self._history()
        ok, delta = is_stable(hist, count=self.count, threshold=self.threshold)
        return {
            "stableFramesRequired": self.count,
            "deltaThreshold": self.threshold,
            "timeoutS": self.timeout_s,
            "historyLength": len(hist),
            "currentlyStable": ok,
            "meanFrameDelta": round(delta, 3),
            "streamSource": "scrcpy" if self.scrcpy is not None else "none",
        }
