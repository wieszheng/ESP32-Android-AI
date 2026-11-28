"""P0-2: bind an input action to the exact screenshot the agent looked at.

Problem this solves
-------------------
Without a binding, an external Agent can act on a stale frame: it takes a
screenshot, thinks for a while (or the phone rotates / the app navigates), then
taps coordinates that no longer mean the same thing. The reference project
``shenlan-ai/esp32-android-agent`` solves this with an ``observation_id`` that
expires after 60 s and is invalidated by any submitted input.

Model
-----
* Every ``screenshot`` issues one Observation (id + frame time + pixel size +
  source) and SUPERSEDES any older active one.
* An input action may pass ``observation_id``. The id must exist, be active,
  be younger than the TTL, and match the current video source resolution.
* A SUCCESSFUL input consumes the observation, forcing a fresh screenshot
  before the next action ("observe -> one action -> observe"). A failed action
  does not consume it, so the agent can retry the same observation.
* ``stop`` and a new screenshot invalidate all / the previous observation.

Compatibility: strict mode is OPT-IN (``ANDROID_AGENT_OBSERVATION_STRICT=1``).
In the default lenient mode an action without an id behaves exactly as before,
so existing 26 tools, ``intent_run`` and every smoke script keep working while
external Agents can already adopt the contract. ``device_status`` advertises
the mode. This module is pure state + decisions; no BLE, no adb, no I/O.
"""
from __future__ import annotations

import datetime as _dt
import time
import uuid
from dataclasses import dataclass

from . import config as C
from .session import CommandError


@dataclass
class Observation:
    id: str
    created_at: float                 # time.monotonic(), TTL accounting
    frame_time: str                   # wall-clock ISO 8601, for humans
    width: int
    height: int
    source: str
    state: str = "active"             # active | consumed | superseded | expired | invalidated
    reason: str = ""

    def as_dict(self) -> dict:
        return {"id": self.id, "frameTime": self.frame_time,
                "width": self.width, "height": self.height,
                "source": self.source, "state": self.state,
                "reason": self.reason}


class ObservationStore:
    """In-memory, bounded store. All decisions are injectable via `now`."""

    def __init__(self, ttl_s: float | None = None, strict: bool | None = None,
                 max_items: int = 32) -> None:
        self.ttl_s = float(ttl_s if ttl_s is not None else C.OBSERVATION_TTL_S)
        self.strict = bool(C.OBSERVATION_STRICT if strict is None else strict)
        self.max_items = max(4, int(max_items))
        self._items: dict[str, Observation] = {}
        self._order: list[str] = []
        self._seq = 0

    def _new_id(self) -> str:
        self._seq += 1
        return f"obs-{self._seq:04d}-{uuid.uuid4().hex[:8]}"

    def issue(self, width: int, height: int, source: str = "screencap",
              frame_time: str | None = None, now: float | None = None) -> Observation:
        """New frame -> new id; every older active observation is superseded."""
        for o in self._items.values():
            if o.state == "active":
                o.state = "superseded"
                o.reason = "a newer screenshot was taken"
        obs = Observation(
            id=self._new_id(),
            created_at=time.monotonic() if now is None else now,
            frame_time=frame_time or _dt.datetime.now().isoformat(timespec="milliseconds"),
            width=int(width), height=int(height), source=str(source))
        self._items[obs.id] = obs
        self._order.append(obs.id)
        while len(self._order) > self.max_items:
            self._items.pop(self._order.pop(0), None)
        return obs

    def _expire(self, o: Observation, now: float) -> None:
        if o.state == "active" and now - o.created_at > self.ttl_s:
            o.state = "expired"
            o.reason = f"older than {self.ttl_s:g}s; retake a screenshot"

    def validate(self, obs_id: str | None, width: int | None = None,
                 height: int | None = None, now: float | None = None,
                 strict: bool | None = None) -> Observation | None:
        """Return the active Observation, or raise CommandError.

        Lenient mode with no id returns None (no binding requested). Strict mode
        always requires a valid id -- this is what an external Agent should use.
        """
        need_strict = self.strict if strict is None else strict
        if obs_id is None or obs_id == "":
            if need_strict:
                raise CommandError(
                    "observation_id is required in strict mode: call screenshot "
                    "first and pass its observationId")
            return None
        if not isinstance(obs_id, str):
            raise CommandError("observation_id: expected a string")
        o = self._items.get(obs_id)
        if o is None:
            raise CommandError(
                f"unknown observation_id {obs_id!r}: it was never issued, "
                "expired out of the bounded store, or belongs to another daemon")
        self._expire(o, time.monotonic() if now is None else now)
        if o.state != "active":
            raise CommandError(
                f"observation {obs_id!r} is {o.state} ({o.reason}); "
                "take a new screenshot before acting")
        if width is not None and height is not None and \
                (int(width), int(height)) != (o.width, o.height):
            o.state, o.reason = "invalidated", "display resolution changed"
            raise CommandError(
                f"observation {obs_id!r} resolution changed: captured at "
                f"{o.width}x{o.height}, video source is now "
                f"{int(width)}x{int(height)}; retake a screenshot "
                "(and re-check calibration)")
        return o

    def consume(self, obs_id: str | None, reason: str = "input applied",
                now: float | None = None) -> bool:
        """Invalidate after a SUCCESSFUL input. Returns True if it was active."""
        if not obs_id:
            return False
        o = self._items.get(obs_id)
        if o is None:
            return False
        self._expire(o, time.monotonic() if now is None else now)
        if o.state != "active":
            return False
        o.state, o.reason = "consumed", reason
        return True

    def invalidate(self, obs_id: str, reason: str) -> bool:
        o = self._items.get(obs_id)
        if o is None or o.state != "active":
            return False
        o.state, o.reason = "invalidated", reason
        return True

    def invalidate_all(self, reason: str) -> int:
        n = 0
        for o in self._items.values():
            if o.state == "active":
                o.state, o.reason = "invalidated", reason
                n += 1
        return n

    def get(self, obs_id: str) -> Observation | None:
        return self._items.get(obs_id)

    def status(self) -> dict:
        active = [o.id for o in self._items.values() if o.state == "active"]
        return {
            "strict": self.strict,
            "ttlSeconds": self.ttl_s,
            "active": active,
            "activeCount": len(active),
            "lastId": self._order[-1] if self._order else None,
            "totalIssued": self._seq,
            "policy": {
                "expiresAfterSeconds": self.ttl_s,
                "invalidatedBy": ["a new screenshot", "a successful input",
                                  "stop", "a resolution change"],
                "failedActionsDoNotConsume": True,
                "strictModeEnv": "ANDROID_AGENT_OBSERVATION_STRICT=1",
            },
        }
