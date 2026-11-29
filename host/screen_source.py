"""L2: ON-DEMAND stable-frame capture. No ffmpeg, no 30 fps H.264 stream.

Why this changed (2026-11-29)
-----------------------------
The previous `ScreenSource` read a short fingerprint ring that the *scrcpy
decoder* filled at 30 fps. That tied "is the UI still?" to a permanent video
pipeline with a cold-start race, possible 0 decoded frames after a HOGP
takeover, and an ffmpeg binary dependency.

Frames are now captured ON DEMAND with `adb exec-out screencap -p`. A short
burst of consecutive frames is compared by 64px grey fingerprint; the last
frame is returned only once N consecutive samples are similar (or, on
timeout, with `stable=false` and the evidence explaining why). This mirrors
the upstream esp32agent CLI, whose `screenshot` is also "the screen after the
last action has settled".

Pure host side. Offline callers can inject a `history` provider and a
`clock`/`sleep` pair, so the whole policy stays assertable without adb/BLE.
"""
from __future__ import annotations

import asyncio
import io
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from PIL import Image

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
                  "settledSeconds": round(self.waited_s, 3),
                  "captureMode": C.FRAME_CAPTURE_MODE,
                  "screenOff": FrameSource.looks_off(self.frame)})
        if not self.stable:
            d["warning"] = (
                "STALE: the screen had not settled when this frame was taken "
                f"({self.reason}, delta={round(self.mean_delta, 3)}, "
                f"samples={self.samples}). Wait and screenshot again before "
                "deciding the next action.")
        return d


def mean_abs_delta(a: bytes, b: bytes) -> float:
    """Mean absolute 8-bit grey difference between two fingerprints."""
    if not a or not b or len(a) != len(b):
        return 255.0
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


def fingerprint(png: bytes) -> bytes:
    """Deterministic 64px grey thumbnail of one captured frame."""
    im = Image.open(io.BytesIO(png)).convert("L")
    im.thumbnail((64, 64))
    return im.tobytes()


class FrameRing:
    """On-demand frame fingerprint ring (never fed by a video decoder)."""

    def __init__(self, keep: int = 16) -> None:
        self._items: list[dict] = []
        self._keep = keep
        self._seq = 0
        self._last: Frame | None = None

    def push(self, frame: Frame) -> None:
        self._seq += 1
        self._items.append({"fingerprint": fingerprint(frame.png),
                            "luma": frame.luma, "at": time.time(),
                            "seq": self._seq})
        if len(self._items) > self._keep:
            self._items.pop(0)
        self._last = frame

    def history(self) -> list[dict]:
        return list(self._items)

    def clear(self) -> None:
        self._items.clear()
        self._last = None

    @property
    def last(self) -> Frame | None:
        return self._last


class ScreenSource:
    """Stable-frame facade. Actively samples on-demand captures by default."""

    def __init__(self, frames: FrameSource, scrcpy: Any = None, *,
                 history: Optional[Callable[[], list[dict]]] = None,
                 count: int = C.STABLE_FRAME_COUNT,
                 threshold: float = C.STABLE_FRAME_DIFF,
                 timeout_s: float = C.STABLE_FRAME_TIMEOUT_S,
                 poll_s: float = C.STABLE_POLL_S,
                 max_samples: int = C.FRAME_CAPTURE_MAX_SAMPLES,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.frames = frames
        self.scrcpy = scrcpy
        # Injected provider = legacy/offline test mode (passive polling).
        # None = real on-demand mode (this object drives the captures).
        self._external_history = history
        self._ring = FrameRing()
        self._history = history or (lambda: self._ring.history())
        self.count = count
        self.threshold = threshold
        self.timeout_s = timeout_s
        self.poll_s = poll_s
        self.max_samples = max_samples
        self._clock = clock
        self._sleep = sleep

    async def wait_stable(self, timeout_s: float | None = None
                          ) -> tuple[bool, str, float, int, float]:
        """Settle after an action.

        With an injected ``history`` this is passive polling (offline
        determinism). In the real runtime there is NO video decoder feeding a
        ring any more, so passive polling would spin forever on an empty
        history. Delegate to the active on-demand sampler instead: take a short
        burst of screencaps until the UI is still. Used by DeviceSession
        between an input and its assertion.
        """
        if self._external_history is None:
            sf = await self._sample_stable()
            return (sf.stable, sf.reason, sf.mean_delta, sf.samples,
                    sf.waited_s)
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
                if self._clock() - started >= min(limit, C.ACTION_SETTLE_S):
                    return (False, "no-frame-history", last_delta, samples,
                            self._clock() - started)
            elif self._clock() - started >= limit:
                return (False, "timeout", last_delta, samples,
                        self._clock() - started)
            await self._sleep(self.poll_s)

    async def _grab(self) -> Frame:
        """Capture one frame OFF the event loop.

        `FrameSource.capture()` is a synchronous `adb exec-out screencap -p`
        (~0.5 s each) and a screenshot takes a BURST of them. Running those
        inline would block the MCP stdio loop for seconds, so even
        link_status / ping / the background recovery task could not run while
        a tool was capturing. to_thread keeps the connection responsive.
        """
        return await asyncio.to_thread(self.frames.capture)

    async def _sample_stable(self) -> StableFrame:
        """Actively capture frames until the UI stops changing.

        `is_stable()` cannot decide anything until it holds `count`
        consecutive frames. On a slow wireless-adb link a single
        `adb exec-out screencap -p` can cost ~3.7 s, so the old wall-clock
        timeout (4.0 s) fired after only 2 frames and returned
        `stable=false` from an UNDECIDABLE state -- every screenshot looked
        STALE and the external Agent never dared to act (real --live-loop
        finding, 2026-11-29). The soft timeout therefore only applies AFTER
        enough samples exist; before that we keep sampling, bounded by
        `max_samples` so a hung capture can never spin forever.
        """
        started = self._clock()
        while True:
            f = await self._grab()
            self._ring.push(f)
            hist = self._ring.history()
            waited = self._clock() - started
            enough = len(hist) >= self.count
            ok, delta = (is_stable(hist, count=self.count,
                                   threshold=self.threshold)
                         if enough else (False, 255.0))
            if ok:
                return StableFrame(f, True, "stable", delta, len(hist), waited)
            # Hard ceiling always wins: never spin forever on a hung capture.
            if len(hist) >= self.max_samples:
                return StableFrame(f, False, "sample-limit", delta,
                                   len(hist), waited)
            # Soft timeout is meaningful only once stability is decidable.
            if enough and waited >= self.timeout_s:
                return StableFrame(f, False, "unsettled-on-timeout",
                                   delta, len(hist), waited)
            await self._sleep(self.poll_s)

    async def capture_stable(self, *, wait: bool = True) -> StableFrame:
        """Wait for stillness, then capture in the physical pixel domain."""
        if not wait:
            f = await self._grab()
            return StableFrame(f, False, "wait-disabled", 255.0, 0, 0.0)
        if self._external_history is not None:
            # Legacy injected-history path: keeps offline probes deterministic.
            stable, reason, delta, samples, waited = await self.wait_stable()
            f = await self._grab()
            self._ring.push(f)
            return StableFrame(f, stable, reason, delta, samples, waited)
        return await self._sample_stable()

    def mark_action(self) -> None:
        """Drop the pre-action steady window so the next capture is honest."""
        self._ring.clear()

    def status(self) -> dict:
        hist = self._history()
        ok, delta = is_stable(hist, count=self.count, threshold=self.threshold)
        return {
            "captureMode": C.FRAME_CAPTURE_MODE,
            "stableFramesRequired": self.count,
            "deltaThreshold": self.threshold,
            "timeoutS": self.timeout_s,
            "maxSamples": self.max_samples,
            "historyLength": len(hist),
            "currentlyStable": ok,
            "meanFrameDelta": round(delta, 3),
            "streamSource": "none (on-demand screencap)",
        }
