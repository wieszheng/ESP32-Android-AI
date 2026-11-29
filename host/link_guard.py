"""L1: serialised BLE CLI writes + idle-only, forgiving liveness probing.

Root cause of the "link jitter" seen in the first real-device task
(2026-11-29): ``link_worker._watchdog`` sent ``ping`` every 5 s *unconditionally*,
concurrently with business commands. Both went through the same
``BleSession._send`` -> ``CryptSession.send`` (which advances a GCM counter)
with no lock, so WinRT could interleave two ``write_gatt_char(response=True)``
calls. The ping also used a 3.0 s timeout -- shorter than COMMAND_TIMEOUT_S --
and a single miss emitted ``broken``, which retired the whole worker, waited
the 5 s ACL cooldown and cold-started a brand-new process (>45 s on WinRT).
Because REPLAY=False (P0-8: never auto-replay an interrupted HID command),
every in-flight action failed with "NOT replayed -- retry".

Design:
  * ``LinkGuard`` owns ONE asyncio.Lock around every command, including the
    watchdog probe. No two writes can be in flight at once.
  * The watchdog only probes after a *true* idle window (last command finished
    + LINK_GUARD_IDLE_S). A busy link is by definition alive.
  * A missed probe is retried in-process (half-open) and only counted after
    the retry also fails; LINK_GUARD_FAILS consecutive rounds are required
    before declaring the link broken.
  * Nothing changes about REPLAY=False or the fresh-process reconnect: a real
    drop still goes through resilience.ResilientSession unchanged.

Pure host side, no firmware change. ``MockSession`` works too, so the whole
policy is assertable offline (scripts/l1l4-probe.py).
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Optional

from . import config as C


class LinkGuard:
    """Serialise CLI traffic and decide when the link is really broken.

    ``probe`` is injected so offline probes can simulate timeouts without a
    BLE stack. Production passes ``sess.command`` (see link_worker.py).
    """

    def __init__(
        self,
        probe: Callable[[str, float], Awaitable[Any]],
        *,
        idle_s: float = C.LINK_GUARD_IDLE_S,
        timeout_s: float = C.LINK_GUARD_TIMEOUT_S,
        fails: int = C.LINK_GUARD_FAILS,
        halfopen_s: float = C.LINK_GUARD_HALFOPEN_S,
        retry_s: float = C.LINK_GUARD_RETRY_S,
        on_broken: Optional[Callable[[str], Awaitable[None]]] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._probe = probe
        self._idle_s = idle_s
        self._timeout_s = timeout_s
        self._fails = max(1, fails)
        self._halfopen_s = halfopen_s
        self._retry_s = retry_s
        self._on_broken = on_broken
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._last_activity = clock()
        self._inflight = 0
        self._failures = 0
        self._probes = 0
        self._broken: Optional[str] = None
        self._stop = asyncio.Event()

    # --- public state --------------------------------------------------------
    @property
    def broken(self) -> Optional[str]:
        return self._broken

    @property
    def inflight(self) -> int:
        return self._inflight

    @property
    def failures(self) -> int:
        return self._failures

    @property
    def probes(self) -> int:
        return self._probes

    def status(self) -> dict:
        return {
            "serialised": True,
            "inflight": self._inflight,
            "idleS": round(self._clock() - self._last_activity, 3),
            "idleThresholdS": self._idle_s,
            "probeTimeoutS": self._timeout_s,
            "consecutiveFailures": self._failures,
            "failureThreshold": self._fails,
            "probes": self._probes,
            "broken": self._broken,
            "replay": False,
        }

    def stop(self) -> None:
        self._stop.set()

    # --- command path --------------------------------------------------------
    async def command(self, line: str, timeout: float | None = None) -> Any:
        """Run one CLI command under the shared lock, marking real activity.

        Both the watchdog probe and every business command go through here, so
        WinRT never sees two overlapping GATT writes with different GCM nonces.
        """
        if self._broken:
            raise RuntimeError(f"link broken: {self._broken}")
        async with self._lock:
            self._inflight += 1
            try:
                return await self._probe(line, timeout or self._timeout_s)
            finally:
                self._inflight -= 1
                # A completed command is the strongest liveness signal there
                # is: reset the failure counter and the idle clock.
                self._last_activity = self._clock()
                self._failures = 0

    # --- watchdog path -------------------------------------------------------
    async def run_watchdog(self, period_s: float = C.LINK_GUARD_PROBE_S) -> None:
        """Idle-aware liveness loop. Returns when stop() is called or broken."""
        while not self._stop.is_set():
            await self._sleep(period_s)
            if self._stop.is_set():
                return
            reason = await self.probe_idle()
            if reason is not None:
                self._broken = reason
                if self._on_broken is not None:
                    await self._on_broken(reason)
                return

    async def probe_idle(self) -> Optional[str]:
        """One watchdog round. Returns a broken reason, or None if healthy.

        Skipped entirely when a command is in flight or the link was active
        inside the idle window -- no pointless ping, no GATT contention.
        """
        if self._broken:
            return self._broken
        if self._inflight > 0:
            return None
        if self._clock() - self._last_activity < self._idle_s:
            return None
        if self._lock.locked():
            return None

        # Half-open: a single missed reply is retried in-process before it
        # counts. Only a *consecutive* run of failed rounds tears the link down.
        last_error = ""
        for attempt in (1, 2):
            try:
                async with self._lock:
                    self._probes += 1
                    await self._probe("ping", self._timeout_s)
                self._last_activity = self._clock()
                self._failures = 0
                return None
            except Exception as e:  # noqa: BLE071 - probe may raise anything
                last_error = f"{type(e).__name__}: {e}"
                if attempt == 1:
                    await self._sleep(self._halfopen_s)
        self._failures += 1
        if self._failures >= self._fails:
            return (f"keepalive: {self._failures} consecutive failed probe "
                    f"rounds ({last_error})")
        await self._sleep(self._retry_s)
        return None
