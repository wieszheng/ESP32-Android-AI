"""intent_* write side: save / delete / export / import / replay recipes.

The read side (list / show) is in daemon.py; this module owns the store so all
writes go through one validated, atomic path. Layout in ANDROID_AGENT_HOME:

    intents.json  = { "<name>": {"prompt": "...", "hints": [...],
                                  "steps": [ ... ], "created": "...",
                                  "updated": "..."} }

Steps use 0-1000 screen units (upstream convention, docs/agent-rules.md) and
are converted to pixels at replay time against the *current* frame size.
Coordinates and actions are validated at save time by host/validate.py.
"""
from __future__ import annotations

import datetime
import json
import os
import tempfile
from typing import Any

from . import config as C
from . import validate as V
from .session import CommandError

MAX_HINTS = 6
MAX_HINT_LEN = 200
MAX_PROMPT_LEN = 1000
MAX_IMPORT_BYTES = 256 * 1024


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _load() -> dict:
    if not C.INTENTS_FILE.exists():
        return {}
    try:
        data = json.loads(C.INTENTS_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    # Backwards compatibility: early stores were {"name": [steps]}.
    out: dict = {}
    for name, entry in data.items():
        if isinstance(entry, list):
            out[name] = {"steps": entry, "prompt": "", "hints": []}
        elif isinstance(entry, dict):
            out[name] = entry
    return out


def _atomic_write(data: dict) -> None:
    C.INTENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    fd, tmp = tempfile.mkstemp(prefix="intents-", suffix=".json",
                               dir=str(C.INTENTS_FILE.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, C.INTENTS_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _public(name: str, entry: dict) -> dict:
    return {"name": name, "prompt": entry.get("prompt", ""),
            "hints": list(entry.get("hints", [])),
            "steps": list(entry.get("steps", [])),
            "created": entry.get("created"), "updated": entry.get("updated")}


def list_names() -> list[str]:
    return sorted(_load().keys())


def show(name: str) -> dict:
    key = V.intent_name(name)
    entry = _load().get(key)
    if entry is None:
        raise CommandError(f"intent {key!r} not found")
    return _public(key, entry)


def save(name: str, steps: Any, prompt: str = "", hints: Any = None,
         overwrite: bool = False) -> dict:
    key = V.intent_name(name)
    validated = V.intent_steps(steps)
    p = " ".join(str(prompt or "").split())[:MAX_PROMPT_LEN]
    V.secret_free(p)
    hs: list[str] = []
    if hints is not None:
        if not isinstance(hints, list) or len(hints) > MAX_HINTS:
            raise CommandError(f"hints: expected a list of at most {MAX_HINTS}")
        for h in hints:
            hs.append(V.plain_text(h, "hint", MAX_HINT_LEN, allow_unicode=True))
    data = _load()
    if key in data and not overwrite:
        raise CommandError(f"intent {key!r} already exists (pass overwrite=true)")
    now = _now()
    entry = {"prompt": p, "hints": hs, "steps": validated,
             "created": data.get(key, {}).get("created", now), "updated": now}
    data[key] = entry
    _atomic_write(data)
    return _public(key, entry)


def delete(name: str) -> dict:
    key = V.intent_name(name)
    data = _load()
    if key not in data:
        raise CommandError(f"intent {key!r} not found")
    entry = data.pop(key)
    _atomic_write(data)
    return {"deleted": key, "steps": len(entry.get("steps", []))}


def export_all() -> str:
    return json.dumps({k: _public(k, v) for k, v in _load().items()},
                      ensure_ascii=False, indent=2)


def import_data(raw: str, overwrite: bool = False) -> dict:
    if len(raw) > MAX_IMPORT_BYTES:
        raise CommandError("import: payload too large")
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as e:
        raise CommandError(f"import: invalid JSON: {e}")
    if not isinstance(obj, dict):
        raise CommandError("import: expected an object keyed by intent name")
    data = _load()
    added, skipped = [], []
    for name, entry in obj.items():
        key = V.intent_name(name)
        steps = entry.get("steps", []) if isinstance(entry, dict) else entry
        validated = V.intent_steps(steps)
        if key in data and not overwrite:
            skipped.append(key)
            continue
        now = _now()
        data[key] = {"prompt": str(entry.get("prompt", ""))[:MAX_PROMPT_LEN]
                     if isinstance(entry, dict) else "",
                     "hints": list(entry.get("hints", []))[:MAX_HINTS]
                     if isinstance(entry, dict) else [],
                     "steps": validated,
                     "created": now, "updated": now}
        added.append(key)
    _atomic_write(data)
    return {"added": added, "skipped": skipped, "total": len(data)}


def replay_args(step: dict, width: int, height: int) -> tuple[str, dict]:
    """Convert one 0-1000-unit step into an MCP tool call (name, arguments)."""
    action = step["action"]

    def sx(v: float) -> float:
        return v * width / 1000.0

    def sy(v: float) -> float:
        return v * height / 1000.0

    if action == "tap":
        return "tap", {"x": sx(step["x"]), "y": sy(step["y"]),
                       "count": step.get("count", 1)}
    if action == "longpress":
        return "longpress", {"x": sx(step["x"]), "y": sy(step["y"]),
                            "ms": step.get("ms", 1500)}
    if action == "swipe":
        return "swipe", {"x1": sx(step["x1"]), "y1": sy(step["y1"]),
                         "x2": sx(step["x2"]), "y2": sy(step["y2"])}
    if action == "scroll":
        return "scroll", {"x": sx(step["x"]), "y": sy(step["y"]),
                          "amount": step.get("amount", 5),
                          "pan": step.get("pan", 0)}
    if action == "path":
        # Upstream Actor uses 0-1000 units; both axes scale to the current
        # frame, so a saved recipe is resolution-independent.
        return "path", {
            "points": [[sx(p[0]), sy(p[1])] for p in step["points"]],
            "step": step.get("step", C.DEFAULT_SPEED)}
    if action == "circle":
        # R is in X units upstream: scale by width on BOTH axes so the shape
        # stays a circle instead of stretching into an ellipse on a tall screen.
        return "circle", {"x": sx(step["x"]), "y": sy(step["y"]),
                          "r": sx(step["r"]),
                          "segments": step.get("segments",
                                               C.CIRCLE_DEFAULT_SEGMENTS),
                          "step": step.get("step", C.DEFAULT_SPEED)}
    if action == "type_text":
        return "type_text", {"text": step["text"]}
    if action == "press_key":
        return "press_key", {"key": step["text"]}
    if action == "press_button":
        return "press_button", {"button": step["text"]}
    if action in ("wake", "screenshot"):
        return action, {}
    if action == "wait":
        return "wait", {"ms": step.get("ms", 300)}
    raise CommandError(f"step: unknown action {action!r}")
