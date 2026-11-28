"""Pure math for continuous strokes on the RELATIVE BLE HID mouse.

Upstream ``onehumanbeing/esp32-iphone-agent`` exposes ``path X1 Y1 ...`` and
``circle X Y R`` in its iOS Actor prompt, but the board itself only knows the
atomic ``press`` / ``move`` / ``release`` commands -- the App discretises a
stroke into a sequence of mouse moves. We do the same on the host.

A single firmware ``move dx dy step`` is bounded by config.h:
``ceil(hypot(dx,dy)/step) <= MOVE_MAX_REPORTS`` and ``|dx|,|dy| <=
MOVE_MAX_UNITS``. Long segments are therefore SPLIT (never clamped: clamping
to Span{W,H} like pointer.delta_px_to_hid would silently deform the drawing).
Splitting uses integer HID endpoints so the sum of the sub-moves is exactly
the original segment -- no drift accumulates along a 20-point stroke.

No I/O here: everything is a plain function so scripts/g-probe.py can assert
the geometry and the budget without a phone or a board.
"""
from __future__ import annotations

import math

from . import config as C
from .session import CommandError


def _finite(v, name: str) -> float:
    # bool is an int in Python; accepting it would silently turn `true` into 1.
    # Strings are refused too, matching validate.number(): only real numbers
    # ever reach the HID geometry math.
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise CommandError(f"{name}: expected a number, got {v!r}")
    f = float(v)
    if not math.isfinite(f):
        raise CommandError(f"{name}: must be finite (got {v!r})")
    return f


def check_step(step) -> int:
    """Firmware moveArgs(): step 1..40, default STEP=2 (calibrated region)."""
    f = _finite(step, "step")
    s = int(f)
    if s != f or not (C.STEP_MIN <= s <= C.STEP_MAX):
        raise CommandError(f"step: expected an integer {C.STEP_MIN}..{C.STEP_MAX}")
    return s


def check_segments(n) -> int:
    f = _finite(n, "segments")
    s = int(f)
    if s != f or not (C.CIRCLE_MIN_SEGMENTS <= s <= C.CIRCLE_MAX_SEGMENTS):
        raise CommandError(
            f"segments: expected an integer {C.CIRCLE_MIN_SEGMENTS}.."
            f"{C.CIRCLE_MAX_SEGMENTS}")
    return s


def _to_hid(px: float, py: float) -> tuple[int, int]:
    """Relative pixel delta -> integer HID units, WITHOUT Span clamping."""
    return (round(_finite(px, "x") / C.PIXELS_PER_HID_UNIT),
            round(_finite(py, "y") / C.PIXELS_PER_HID_UNIT))


def report_count(dx: int, dy: int, step: int) -> int:
    """Same formula as firmware moveWithinBudget()."""
    return math.ceil(math.hypot(dx, dy) / step) if (dx or dy) else 0


def _segment_moves(x0: int, y0: int, x1: int, y1: int,
                   step: int) -> list[tuple[int, int]]:
    """Split one HID-space segment into budget-safe integer sub-moves."""
    dx, dy = x1 - x0, y1 - y0
    if dx == 0 and dy == 0:
        return []
    parts = max(1,
                math.ceil(report_count(dx, dy, step) / C.MOVE_MAX_REPORTS),
                math.ceil(abs(dx) / C.MOVE_MAX_UNITS),
                math.ceil(abs(dy) / C.MOVE_MAX_UNITS))
    out: list[tuple[int, int]] = []
    prev_x, prev_y = x0, y0
    for i in range(1, parts + 1):
        t = i / parts
        cur_x = x0 + round(dx * t)
        cur_y = y0 + round(dy * t)
        mx, my = cur_x - prev_x, cur_y - prev_y
        if mx or my:
            out.append((mx, my))
        prev_x, prev_y = cur_x, cur_y
    return out


def path_moves(points, step=C.DEFAULT_SPEED) -> tuple[list[tuple[int, int]], int]:
    """Pixel polyline -> (list of (dx,dy) HID moves, total report count).

    ``points`` is a validated list of (x, y) pixel pairs; the FIRST point is
    the anchor reached by Pointer.move_to() before the button is pressed.
    """
    st = check_step(step)
    if not isinstance(points, (list, tuple)) or len(points) < C.STROKE_MIN_POINTS:
        raise CommandError(f"path: need at least {C.STROKE_MIN_POINTS} points")
    if len(points) > C.CIRCLE_MAX_SEGMENTS + 1:
        # path_moves() also serves circle_points(), whose default 36 segments
        # produce 37 nodes. The 2..20 limit in validate.stroke_points() is the
        # upstream Actor *path* convention, not a geometry limit.
        raise CommandError(
            f"path: too many points ({len(points)} > "
            f"{C.CIRCLE_MAX_SEGMENTS + 1})")
    clean: list[tuple[float, float]] = []
    for i, p in enumerate(points, 1):
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            raise CommandError(f"path point {i}: expected [x, y]")
        clean.append((_finite(p[0], f"point {i}.x"),
                      _finite(p[1], f"point {i}.y")))
    ox, oy = clean[0]
    # Integer HID nodes relative to the anchor: splitting on these keeps the
    # sum of sub-moves exactly equal to the whole stroke.
    nodes = [_to_hid(px - ox, py - oy) for px, py in clean]
    moves: list[tuple[int, int]] = []
    for a, b in zip(nodes, nodes[1:]):
        moves.extend(_segment_moves(a[0], a[1], b[0], b[1], st))
    if not moves:
        raise CommandError("path: all points are identical (nothing to draw)")
    if len(moves) > C.STROKE_MAX_COMMANDS:
        raise CommandError(
            f"path: {len(moves)} move commands exceeds "
            f"STROKE_MAX_COMMANDS={C.STROKE_MAX_COMMANDS}")
    reports = 0
    for dx, dy in moves:
        n = report_count(dx, dy, st)
        if (n > C.MOVE_MAX_REPORTS or abs(dx) > C.MOVE_MAX_UNITS or
                abs(dy) > C.MOVE_MAX_UNITS):
            raise CommandError(f"path: internal budget error for move {dx},{dy}")
        reports += n
    if reports > C.STROKE_MAX_REPORTS:
        raise CommandError(
            f"path: {reports} reports exceeds STROKE_MAX_REPORTS="
            f"{C.STROKE_MAX_REPORTS}")
    return moves, reports


def circle_points(cx: float, cy: float, r: float,
                  segments=C.CIRCLE_DEFAULT_SEGMENTS) -> list[tuple[float, float]]:
    """Closed polygon approximating a circle in PIXEL space (first == last).

    ``r`` is a pixel radius on both axes (upstream: "R is the radius in x
    units"), so intent replay scales it by width/1000 and never by height --
    a circle stays a circle instead of becoming an ellipse.
    """
    n = check_segments(segments)
    cx, cy, r = (_finite(cx, "cx"), _finite(cy, "cy"), _finite(r, "r"))
    if r <= 0:
        raise CommandError("circle: radius must be positive")
    pts = [(cx + r * math.cos(2 * math.pi * i / n),
            cy + r * math.sin(2 * math.pi * i / n)) for i in range(n)]
    pts.append(pts[0])          # exact closure, no float drift at 2*pi
    return pts
