"""P0-9 boundary validation: one choke point for every external argument.

The firmware command DSL is a plain ``"<id> <cmd> <args>\\n"`` line with a
256-byte buffer (firmware/src/config.h CMD_MAX). Anything reaching
``session.command()`` must therefore be finite, bounded, and free of control
characters -- a newline in a tool argument would otherwise smuggle a second
command into the board. The line terminator above is serial framing only: a
BLE GATT write is already length-delimited and must NOT carry a trailing
newline (the firmware strips at most one trailing CR/LF for old clients).
All rules live here so actions.py / daemon.py never have to guess.

Policy: reject malformed input (wrong type, NaN/Inf, control characters),
clamp out-of-range numeric values, and never silently truncate text.

Two different text policies (E6):
  * ``text_safety`` / ``plain_text``  -> text appended to a firmware command
    line. Control characters (including LF) would smuggle a second command,
    so ALL of them are refused.
  * ``clipboard_text``               -> text carried by scrcpy's binary,
    length-prefixed SET_CLIPBOARD message. It never touches the firmware
    command parser, so multi-line text (TAB/LF/CR) is legitimate and must be
    preserved; only true control characters (NUL, ESC, DEL, C1) are refused.
"""
from __future__ import annotations

import math
import re
from typing import Any

from . import config as C
from .session import CommandError

# Keep a full framed command well under CMD_MAX=256 even with the id prefix.
MAX_TEXT_LEN = 2000          # total characters accepted by one type_text call
MAX_TOKEN_LEN = 64           # key combo / button / intent name
CMD_ARG_LIMIT = 200          # characters appended to a single firmware command
MAX_INTENT_STEPS = 100
MAX_INTENT_STEP_TEXT = 500
MAX_INTENT_NAME = 64

_INTENT_NAME = re.compile(r"^[\w\-\u4e00-\u9fff][\w\-\u4e00-\u9fff ]{0,63}$")
_KEY_TOKEN = re.compile(r"^[a-z0-9_+.\-]{1,64}$")

# Steps an intent may replay. Coordinates are 0-1000 screen units.
INTENT_ACTIONS = frozenset({
    "tap", "longpress", "swipe", "type_text", "press_key", "press_button",
    "scroll", "wake", "screenshot", "wait", "path", "circle",
})
_SECRET_WORDS = ("password", "passwd", "otp", "one-time code", "验证码",
                 "密码", "令牌", "token")


def number(value: Any, name: str, lo: float | None = None,
           hi: float | None = None) -> float:
    """A finite real number. bool is rejected (it is an int in Python)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CommandError(f"{name}: expected a number, got {type(value).__name__}")
    v = float(value)
    if not math.isfinite(v):
        raise CommandError(f"{name}: must be finite (got {value!r})")
    if lo is not None and v < lo:
        raise CommandError(f"{name}: {v} below minimum {lo}")
    if hi is not None and v > hi:
        raise CommandError(f"{name}: {v} above maximum {hi}")
    return v


def integer(value: Any, name: str, lo: int, hi: int) -> int:
    """Finite integer clamped into [lo, hi]. Accepts numeric strings too."""
    v = number(value, name)
    if v != int(v):
        raise CommandError(f"{name}: expected an integer, got {value!r}")
    return max(lo, min(hi, int(v)))


def point(x: Any, y: Any) -> tuple[float, float]:
    """Screen pixel pair: finite, then clamped into the physical display."""
    from .pointer import clamp_px
    fx = number(x, "x")
    fy = number(y, "y")
    return clamp_px(fx, fy)


# --- G: continuous strokes (path / circle) ----------------------------------
# The BLE HID mouse is RELATIVE: a stroke is press + N atomic `move` + release.
# Pixel coordinates are clamped to the display so a long stroke can never ask
# the pointer to leave the reachable area (it would otherwise accumulate drift
# against the screen edge). host/strokes.py owns the geometry and the firmware
# report budget; this module only validates and normalises external arguments.

def clamp_points(value: Any) -> list[list[float]]:
    """Clamp a polyline into the physical display; NO point-count policy.

    Used by `circle`, whose 36-segment polygon has 37 nodes and therefore
    cannot go through stroke_points()'s 2-20 Actor limit.
    """
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        raise CommandError("points: expected at least 2 [x, y] pairs")
    out: list[list[float]] = []
    for i, p in enumerate(value, 1):
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            raise CommandError(f"points[{i}]: expected [x, y]")
        x, y = point(p[0], p[1])
        out.append([x, y])
    return out


def stroke_points(value: Any) -> list[list[float]]:
    """Tool-level `path`: upstream Actor allows 2-20 points per stroke."""
    if not isinstance(value, (list, tuple)):
        raise CommandError("points: expected a list of [x, y] pairs")
    if len(value) < C.STROKE_MIN_POINTS or len(value) > C.STROKE_MAX_POINTS:
        raise CommandError(
            f"points: expected {C.STROKE_MIN_POINTS}..{C.STROKE_MAX_POINTS} "
            f"points, got {len(value)}")
    return clamp_points(value)


def circle_args(cx: Any, cy: Any, r: Any,
                segments: Any = None) -> tuple[float, float, float, int]:
    """Tool-level `circle`: pixel centre + pixel radius + sample count."""
    x, y = point(cx, cy)
    radius = number(r, "r")
    if radius <= 0:
        raise CommandError("circle: radius must be positive")
    # Clamp (don't reject) so an over-large radius degrades into the biggest
    # drawable circle instead of leaving a held button on error.
    radius = min(radius, float(min(C.SCREEN_W, C.SCREEN_H)))
    n = integer(segments if segments is not None else C.CIRCLE_DEFAULT_SEGMENTS,
                "segments", C.CIRCLE_MIN_SEGMENTS, C.CIRCLE_MAX_SEGMENTS)
    return x, y, radius, n


def stroke_step(value: Any) -> int:
    return integer(value, "step", C.STEP_MIN, C.STEP_MAX)


def token(value: Any, name: str, pattern: re.Pattern | None = None,
          max_len: int = MAX_TOKEN_LEN) -> str:
    """Single-line command argument with no whitespace / control characters."""
    raw = str(value)
    # Check control chars BEFORE strip(): a trailing newline would otherwise
    # be swallowed and a smuggled command fragment could slip through.
    for ch in raw:
        o = ord(ch)
        if o < 32 or o == 127:
            raise CommandError(f"{name}: control character U+{o:04X} is not allowed")
    s = raw.strip()
    if not s:
        raise CommandError(f"{name}: empty")
    if len(s) > max_len:
        raise CommandError(f"{name}: too long ({len(s)} > {max_len})")
    if pattern is not None and not pattern.fullmatch(s):
        raise CommandError(f"{name}: {s!r} contains unsupported characters")
    return s


def key_combo(value: Any) -> str:
    """`ctrl+a`, `alt+tab`, `enter`, ... -- must be a safe single token."""
    # Lowercase BEFORE the pattern check: combos are case-insensitive in the
    # firmware's pressCombo(), so "CTRL+A" is just as valid as "ctrl+a".
    s = str(value).strip().lower()
    s = token(s, "key", _KEY_TOKEN)
    if "++" in s or s.startswith("+") or s.endswith("+"):
        raise CommandError(f"key: malformed combo {s!r}")
    return s


def text_safety(value: Any, name: str = "text",
                max_len: int = MAX_TEXT_LEN) -> str:
    """Length + control-character check that still allows Unicode.

    Used by `type_text` (which filters non-ASCII afterwards) and by the
    clipboard/paste path (which needs real Chinese). Split from plain_text so
    callers can decide their own Unicode policy.
    """
    s = str(value)
    if len(s) > max_len:
        raise CommandError(f"{name}: too long ({len(s)} > {max_len})")
    for ch in s:
        o = ord(ch)
        if o < 32 or o == 127:
            raise CommandError(f"{name}: control character U+{o:04X} is not allowed")
    return s


_CLIPBOARD_WHITESPACE = frozenset("\t\n\r")


def clipboard_text(value: Any, name: str = "text",
                   max_len: int = MAX_TEXT_LEN) -> str:
    """Text destined for the phone clipboard (NOT a firmware command line).

    Multi-line text is legitimate here: TAB/LF/CR are preserved so Chinese
    long text, paragraphs and code snippets paste exactly as given. NUL, ESC,
    DEL and C1 controls are still refused. ``type_text`` keeps the stricter
    ``text_safety()`` because its payload is appended to a firmware command.
    """
    s = str(value)
    if len(s) > max_len:
        raise CommandError(f"{name}: too long ({len(s)} > {max_len})")
    for ch in s:
        o = ord(ch)
        if ch in _CLIPBOARD_WHITESPACE:
            continue
        if o < 32 or o == 127 or 0x80 <= o <= 0x9F:
            raise CommandError(f"{name}: control character U+{o:04X} is not allowed")
    return s


def plain_text(value: Any, name: str = "text",
               max_len: int = MAX_TEXT_LEN,
               allow_unicode: bool = False) -> str:
    """Text destined for a firmware command line.

    Rejects control characters (newlines in particular) and over-long input
    instead of truncating. Unicode is opt-in: the ASCII HID keyboard cannot
    emit it, so callers handling Chinese must route it through the clipboard
    path (see frame_source.py) rather than the `type` command.
    """
    s = text_safety(value, name, max_len)
    if not allow_unicode and any(ord(ch) >= 128 for ch in s):
        raise CommandError(
            f"{name}: non-ASCII character found; the BLE HID keyboard is "
            "ASCII-only (use paste_text for Chinese)")
    return s


def secret_free(s: str) -> None:
    low = s.lower()
    if any(w in low for w in _SECRET_WORDS):
        raise CommandError("refuses secrets / one-time codes")


def intent_name(value: Any) -> str:
    s = token(value, "name", _INTENT_NAME, MAX_INTENT_NAME)
    return " ".join(s.split())


def intent_steps(value: Any) -> list[dict]:
    """Validate a recipe's steps. Coordinates are 0-1000 screen units.

    Kept deliberately strict: an intent is replayed against a real phone, so
    unknown actions, oversized scripts, and control characters are refused at
    save time rather than at run time.
    """
    if not isinstance(value, list):
        raise CommandError("steps: expected a list")
    if len(value) > MAX_INTENT_STEPS:
        raise CommandError(f"steps: too many ({len(value)} > {MAX_INTENT_STEPS})")
    out: list[dict] = []
    for i, raw in enumerate(value, 1):
        if not isinstance(raw, dict):
            raise CommandError(f"step {i}: expected an object")
        action = str(raw.get("action", "")).strip().lower()
        if action not in INTENT_ACTIONS:
            raise CommandError(f"step {i}: unknown action {action!r}")
        step: dict = {"action": action}
        if action in ("tap", "longpress", "scroll"):
            step["x"] = integer(raw.get("x", 500), f"step {i}.x", 0, 1000)
            step["y"] = integer(raw.get("y", 500), f"step {i}.y", 0, 1000)
        elif action == "swipe":
            for k in ("x1", "y1", "x2", "y2"):
                step[k] = integer(raw.get(k, 500), f"step {i}.{k}", 0, 1000)
        elif action == "circle":
            step["x"] = integer(raw.get("x", 500), f"step {i}.x", 0, 1000)
            step["y"] = integer(raw.get("y", 500), f"step {i}.y", 0, 1000)
            # integer() clamps, but a non-positive radius is a malformed
            # recipe (the tool layer rejects it too) -- refuse instead of
            # silently turning r=0 into r=1.
            rv = number(raw.get("r", 100), f"step {i}.r")
            if rv <= 0:
                raise CommandError(f"step {i}.r: radius must be positive")
            step["r"] = integer(rv, f"step {i}.r", 1, 1000)
            step["segments"] = integer(
                raw.get("segments", C.CIRCLE_DEFAULT_SEGMENTS),
                f"step {i}.segments", C.CIRCLE_MIN_SEGMENTS,
                C.CIRCLE_MAX_SEGMENTS)
            step["step"] = integer(raw.get("step", C.DEFAULT_SPEED),
                                   f"step {i}.step", C.STEP_MIN, C.STEP_MAX)
        if action == "path":
            pts = raw.get("points")
            if not isinstance(pts, (list, tuple)) or not (
                    C.STROKE_MIN_POINTS <= len(pts) <= C.STROKE_MAX_POINTS):
                raise CommandError(
                    f"step {i}: path needs {C.STROKE_MIN_POINTS}.."
                    f"{C.STROKE_MAX_POINTS} points")
            norm = []
            for j, p in enumerate(pts, 1):
                if not isinstance(p, (list, tuple)) or len(p) != 2:
                    raise CommandError(f"step {i}.points[{j}]: expected [x, y]")
                norm.append([
                    integer(p[0], f"step {i}.points[{j}].x", 0, 1000),
                    integer(p[1], f"step {i}.points[{j}].y", 0, 1000)])
            step["points"] = norm
            step["step"] = integer(raw.get("step", C.DEFAULT_SPEED),
                                   f"step {i}.step", C.STEP_MIN, C.STEP_MAX)
        if action == "longpress":
            step["ms"] = integer(raw.get("ms", 1500), f"step {i}.ms", 1, 60000)
        if action == "scroll":
            step["amount"] = integer(raw.get("amount", 5), f"step {i}.amount", -127, 127)
            step["pan"] = integer(raw.get("pan", 0), f"step {i}.pan", -127, 127)
        if action == "tap":
            step["count"] = integer(raw.get("count", 1), f"step {i}.count", 1, 5)
        if action == "wait":
            step["ms"] = integer(raw.get("ms", 300), f"step {i}.ms", 0, 60000)
        if action in ("type_text", "press_key", "press_button"):
            txt = plain_text(raw.get("text", raw.get("key", raw.get("button", ""))),
                             f"step {i}.text", MAX_INTENT_STEP_TEXT)
            secret_free(txt)
            step["text"] = txt
        out.append(step)
    return out


def firmware_line(cmd: str, arg: str = "") -> str:
    """Final guard before a command reaches the 256-byte firmware buffer."""
    line = f"{cmd} {arg}".strip()
    if len(line) > CMD_ARG_LIMIT:
        raise CommandError(f"command too long ({len(line)} > {CMD_ARG_LIMIT})")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in line):
        raise CommandError("command contains a control character")
    return line
