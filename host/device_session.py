"""L3: one closed loop for observe -> resolve -> act -> settle -> assert.

Why this exists (2026-11-29 first real-device task): the 28 MCP tools are
stateless single calls. The external Agent had to (1) hand-write a JSON-RPC
file, (2) eyeball a pixel from a screenshot, (3) dispatch `tap`, (4) trust
`status: ok` as proof the UI responded, (5) manually poll `link_status` after
a drop and (6) re-take a screenshot before the 60 s observation TTL expired.
All six were done by hand and all six went wrong.

`DeviceSession` owns that loop IN-PROCESS. It speaks to the existing
`Runtime.call()` dispatcher directly (no JSON-RPC, no file bridge), so the
28-tool contract is untouched. Every step:
  1. `observe()`  -- wait for a stable scrcpy frame, issue a FRESH observation.
  2. `resolve()`  -- turn a UI selector into exact physical-pixel bounds;
                     never eyeball a coordinate.
  3. `act()`      -- dispatch the tool with the fresh observation_id.
  4. settle       -- wait for the post-action frame to become stable again.
  5. `assert_()`  -- verify focus / node / frame-change evidence.
  6. `tool_retry` -- on link drops, poll link_status and replay the step with
                     a newly refreshed observation (REPLAY=False is preserved:
                     we never silently re-send an interrupted HID command).

Assertions are declarative so a TaskRunner / external Agent can supply a goal
without writing JSON per step. Offline probes inject `ui`, `screen` and a
`call` dispatcher to make the loop fully deterministic.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Optional

from . import config as C
from .screen_source import ScreenSource
from .ui_hierarchy import UiHierarchy

Dispatch = Callable[..., Awaitable[dict]]


class AssertionFailed(RuntimeError):
    """An action returned ok but the UI did not show the expected response."""


class DeviceSession:
    def __init__(
        self,
        call: Dispatch,
        observations: Any,
        screen: ScreenSource,
        ui: UiHierarchy,
        link_status: Optional[Callable[[], dict]] = None,
        *,
        retry_max: int = C.SESSION_RETRY_MAX,
        retry_backoff_s: float = C.SESSION_RETRY_BACKOFF_S,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.call = call
        self.observations = observations
        self.screen = screen
        self.ui = ui
        self._link_status = link_status or (lambda: {"connected": True})
        self.retry_max = retry_max
        self.retry_backoff_s = retry_backoff_s
        self._clock = clock
        self._sleep = sleep
        self.trace: list[dict] = []

    # --- 1. observe ----------------------------------------------------------
    async def observe(self) -> dict:
        """Stable frame + a brand-new observation, immediately before acting.

        Refreshing on every step removes the 60 s TTL / human-thinking race:
        the id is issued milliseconds before the HID report, not carried
        across a long reasoning pause.
        """
        sf = await self.screen.capture_stable()
        obs = self.observations.issue(sf.frame.width, sf.frame.height,
                                      sf.frame.source)
        return {"observationId": obs.id, "stable": sf.stable,
                "stabilityReason": sf.reason, "source": sf.frame.source,
                "meanLuma": sf.frame.luma,
                "screenOff": sf.frame.luma < 12.0,
                "meanFrameDelta": round(sf.mean_delta, 3)}

    # --- 2. resolve ----------------------------------------------------------
    def resolve(self, target: Any) -> tuple[int, int] | None:
        """Selector -> exact bounds center; explicit xy still validated.

        An explicit xy is allowed only when it is a dict with BOTH keys and
        inside the calibrated physical domain -- no silent clamping, no
        "looks about right" values from a downscaled screenshot.
        """
        if target is None:
            return None
        if isinstance(target, dict) and "x" in target and "y" in target:
            x, y = int(target["x"]), int(target["y"])
            if not (0 <= x < C.SCREEN_W and 0 <= y < C.SCREEN_H):
                raise ValueError(f"target ({x},{y}) outside physical "
                                 f"{C.SCREEN_W}x{C.SCREEN_H} domain")
            return x, y
        if isinstance(target, dict):
            selector = {k: v for k, v in target.items()
                        if k in ("text", "resource_id", "content_desc",
                                 "package", "clickable", "index")}
            return self.ui.center_of(selector)
        raise ValueError(f"unsupported target {target!r}")

    # --- 3. act --------------------------------------------------------------
    @staticmethod
    def _args_for(action: str, spec: dict, pt: tuple[int, int] | None,
                  pt2: tuple[int, int] | None) -> dict:
        a: dict = {"observation_id": spec.get("_observation_id")}
        if action in ("tap", "longpress", "scroll", "circle"):
            if pt is None:
                raise ValueError(f"{action} needs a resolvable target")
            a.update({"x": pt[0], "y": pt[1]})
        if action == "tap":
            a.update({k: spec[k] for k in ("count", "aim") if k in spec})
        elif action == "longpress" and "ms" in spec:
            a["ms"] = spec["ms"]
        elif action == "swipe":
            if pt is None or pt2 is None:
                raise ValueError("swipe needs both `from` and `to`")
            a.update({"x1": pt[0], "y1": pt[1], "x2": pt2[0], "y2": pt2[1]})
        elif action == "scroll":
            a.update({k: spec[k] for k in ("amount", "pan") if k in spec})
        elif action in ("type_text", "paste_text"):
            a["text"] = spec.get("text", "")
        elif action == "press_key":
            a["key"] = spec.get("key", "")
        elif action == "press_button":
            a["button"] = spec.get("button", "")
        elif action == "circle":
            a.update({k: spec[k] for k in ("r", "segments", "step") if k in spec})
        elif action == "path":
            a["points"] = spec.get("points", [])
        elif action in ("wake", "calibrate"):
            pass                      # binds=True, keep observation_id
        elif action in ("screenshot", "device_info"):
            a.pop("observation_id", None)   # not binds, schema has no such arg
        return a

    # --- 5. assert -----------------------------------------------------------
    async def assert_(self, expectations: Any, timeout_s: float = 5.0) -> dict:
        """Evidence that the UI responded, not just that the tool returned ok."""
        wants = expectations or []
        if isinstance(wants, dict):
            wants = [wants]
        deadline = self._clock() + timeout_s
        results: list[dict] = []
        while True:
            results = [self._check(w) for w in wants]
            if all(r["ok"] for r in results) or not wants:
                return {"ok": True, "checks": results}
            if self._clock() >= deadline:
                return {"ok": False, "checks": results}
            await self._sleep(C.ASSERT_FOCUS_POLL_S)

    def _check(self, w: dict) -> dict:
        kind = w.get("type", "")
        value = str(w.get("value", w.get("contains", "")))
        if kind in ("focus_contains", "focus_package"):
            f = self.ui.focus()
            raw = f.get("raw", "") or ""
            pkg = f.get("package") or ""
            ok = value in raw or value in pkg
            return {"type": kind, "ok": ok, "value": value,
                    "actual": raw[:160] or pkg}
        if kind in ("node_present", "node_absent"):
            found = self.ui.center_of({k: v for k, v in w.items()
                                       if k in ("text", "resource_id",
                                                "content_desc", "package",
                                                "clickable", "index")})
            present = found is not None
            ok = present if kind == "node_present" else not present
            return {"type": kind, "ok": ok, "value": value,
                    "actual": list(found) if found else None}
        if kind == "stable":
            st = self.screen.status()
            return {"type": kind, "ok": bool(st["currentlyStable"]),
                    "value": "stable", "actual": st["meanFrameDelta"]}
        if kind == "always":
            return {"type": kind, "ok": True, "value": "", "actual": None}
        return {"type": kind, "ok": False, "value": value,
                "actual": f"unknown assertion type {kind!r}"}

    # --- 6. retry ------------------------------------------------------------
    async def tool_retry(self, reason: str) -> bool:
        """Poll the local link_status until recovery, then replay the step.

        Matches the G-group smoke policy: never fixed sleep, never assume the
        command was executed (REPLAY=False). The caller re-observes and re-
        dispatches from scratch, which is safe for idempotent navigation.
        """
        deadline = self._clock() + C.SESSION_RECOVERY_TIMEOUT_S
        while self._clock() < deadline:
            st = self._link_status()
            if st.get("connected", False):
                await self._sleep(self.retry_backoff_s)
                return True
            await self._sleep(C.ASSERT_FOCUS_POLL_S)
        return False

    # --- the loop ------------------------------------------------------------
    async def step(self, spec: dict) -> dict:
        action = spec.get("action", "")
        name = spec.get("name", action)
        attempts: list[dict] = []
        for attempt in range(1, self.retry_max + 1):
            entry: dict = {"step": name, "action": action, "attempt": attempt}
            try:
                obs = await self.observe()
                entry["observation"] = obs
                spec = {**spec, "_observation_id": obs["observationId"]}
                pt = self.resolve(spec.get("target"))
                pt2 = self.resolve(spec.get("to"))
                if pt is not None:
                    entry["targetPx"] = list(pt)
                args = self._args_for(action, spec, pt, pt2)
                started = self._clock()
                resp = await self.call(action, args)
                entry["toolStatus"] = resp.get("status", "ok")
                entry["elapsedS"] = round(self._clock() - started, 3)
                # Offline only: advance the synthetic UI so `assert_` judges a
                # real state change. MockSession produces no screen change on
                # its own; on hardware this is a no-op (see UiHierarchy).
                if hasattr(self.ui, "apply_action"):
                    self.ui.apply_action(action, args)
                self.screen.mark_action()
                # settle AFTER the input, then assert on evidence
                await self.screen.wait_stable()
                verdict = await self.assert_(
                    spec.get("expect"), spec.get("assert_timeout_s", 5.0))
                entry["assertion"] = verdict
                entry["ok"] = bool(verdict["ok"])
                if not entry["ok"]:
                    entry["error"] = "assertion failed: UI did not respond as expected"
            except Exception as e:  # noqa: BLE071 - dispatcher raises many types
                entry["ok"] = False
                entry["error"] = f"{type(e).__name__}: {e}"
                dropped = any(k in str(e).lower() for k in
                              ("not replayed", "link broken", "no reply",
                               "timed out", "timeout"))
                if dropped and attempt < self.retry_max:
                    entry["linkRetry"] = await self.tool_retry(str(e))
                    if entry["linkRetry"]:
                        attempts.append(entry)
                        continue
            attempts.append(entry)
            break
        result = {"name": name, "action": action, "ok": bool(
            attempts and attempts[-1].get("ok")), "attempts": attempts}
        self.trace.append(result)
        return result

    def status(self) -> dict:
        return {"screen": self.screen.status(),
                "stepsRun": len(self.trace),
                "passed": sum(1 for t in self.trace if t["ok"])}
