#!/usr/bin/env python3
"""G-group offline probe -- no board, no phone, no adb, no flash.

Gate for the two upstream-parity gaps closed in this group:

  G1  dual-axis `scroll` (vertical Wheel lines + horizontal AC Pan). The
      firmware always accepted `scroll V H`; only the host hard-coded H=0.
  G2  `path` / `circle` continuous strokes (upstream iOS Actor actions).
      host/strokes.py discretises a pixel polyline into press + N atomic
      `move dx dy step` + release, respecting the firmware's report budget.

Checks are static source guards, pure geometry, validation/intent
normalisation, and a recording mock session that verifies the exact BLE HID
command sequence (including release-on-failure). Writes only go to a
throwaway ANDROID_AGENT_HOME.

    python scripts/g-probe.py
"""
from __future__ import annotations

import asyncio
import math
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# MUST precede any host.* import: config.py reads these at import time.
os.environ["ANDROID_AGENT_HOME"] = tempfile.mkdtemp(prefix="androidagent-g-probe-")
os.environ["ANDROID_AGENT_TRANSPORT"] = "mock"
os.environ["ANDROID_AGENT_SCRCPY"] = "0"

from host import config as C              # noqa: E402
from host import validate as V             # noqa: E402
from host import strokes as ST             # noqa: E402
from host import intents as IT             # noqa: E402
from host import daemon as D               # noqa: E402
from host import actions as A              # noqa: E402
from host.frame_source import FrameSource  # noqa: E402
from host.pointer import Pointer           # noqa: E402
from host.session import CommandError, ReplyRouter  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def ck(name: str, cond, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))


def src(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def raises(fn, *args, **kw) -> bool:
    try:
        fn(*args, **kw)
        return False
    except CommandError:
        return True


fw_cfg = src("firmware/src/config.h")
fw_cmd = src("firmware/src/command.cpp")
fw_hid = src("firmware/src/hid_descriptor.h")
config_py = src("host/config.py")
actions_py = src("host/actions.py")
daemon_py = src("host/daemon.py")
validate_py = src("host/validate.py")
intents_py = src("host/intents.py")
strokes_py = src("host/strokes.py")
smoke_py = src("scripts/g-stroke-smoke.py")


def define_int(name: str):
    m = re.search(rf"^#define\s+{name}\s+(-?\d+)L?\b", fw_cfg, re.M)
    return int(m.group(1)) if m else None


# --- 1. firmware <-> host budget parity ------------------------------------
ck("firmware MOVE_MAX_UNITS == host",
   define_int("MOVE_MAX_UNITS") == C.MOVE_MAX_UNITS,
   f"fw={define_int('MOVE_MAX_UNITS')} host={C.MOVE_MAX_UNITS}")
ck("firmware MOVE_MAX_REPORTS == host",
   define_int("MOVE_MAX_REPORTS") == C.MOVE_MAX_REPORTS,
   f"fw={define_int('MOVE_MAX_REPORTS')} host={C.MOVE_MAX_REPORTS}")
ck("firmware STEP == host DEFAULT_SPEED",
   define_int("STEP") == C.DEFAULT_SPEED)
ck("firmware CMD_MAX == host", define_int("CMD_MAX") == C.CMD_MAX_BYTES)
ck("host STROKE_MAX_POINTS == upstream actor 2-20",
   C.STROKE_MIN_POINTS == 2 and C.STROKE_MAX_POINTS == 20)
ck("command ceiling covers max circle segments",
   C.STROKE_MAX_COMMANDS >= C.CIRCLE_MAX_SEGMENTS + 1,
   f"{C.STROKE_MAX_COMMANDS} vs {C.CIRCLE_MAX_SEGMENTS + 1}")
ck("report ceiling is finite and bounded",
   0 < C.STROKE_MAX_REPORTS <= 6000)

# --- 2. static source guards -----------------------------------------------
ck("firmware scroll parses V and H",
   "argNumber(tok[0], 0, -127, 127, v)" in fw_cmd and
   "argNumber(tok[1], 0, -127, 127, h)" in fw_cmd)
ck("firmware scroll writes wheel + pan",
   "hid_mouse_move(0, 0, (int8_t)v, (int8_t)h)" in fw_cmd)
ck("HID descriptor declares Wheel", "Usage (Wheel)" in fw_hid)
ck("HID descriptor declares AC Pan 0x0238",
   "Usage (AC Pan)" in fw_hid and "0x0A, 0x38, 0x02" in fw_hid)
ck("actions.scroll sends BOTH axes", 'f"scroll {v} {h}"' in actions_py)
ck("actions.scroll no longer hard-codes H=0", 'scroll {v} 0' not in actions_py)
ck("actions._stroke presses before moving",
   'await self._cmd("press")' in actions_py)
ck("actions._stroke releases in finally",
   "finally:" in actions_py and 'await self._cmd("release")' in actions_py)
ck("actions._stroke does not mask original error on release failure",
   "except Exception:" in actions_py and "A lost BLE link" in actions_py)
ck("strokes module has no I/O imports",
   not any(k in strokes_py for k in ("import bleak", "import subprocess",
                                     "adb(", "open(")))
ck("strokes never clamps to Span (would deform long strokes)",
   "WITHOUT Span clamping" in strokes_py)
ck("daemon scroll schema exposes pan", '"pan": I' in daemon_py)
ck("daemon registers path + circle", '"name": "path"' in daemon_py and
   '"name": "circle"' in daemon_py)
ck("DEVICE_TOOLS includes path + circle",
   {"path", "circle"}.issubset(D.DEVICE_TOOLS))
ck("CMD_MAP maps path + circle", D.CMD_MAP.get("path") == "path" and
   D.CMD_MAP.get("circle") == "circle")
ck("validate INTENT_ACTIONS includes strokes",
   {"path", "circle"}.issubset(V.INTENT_ACTIONS))
ck("intents.replay_args handles path + circle",
   'action == "path"' in intents_py and 'action == "circle"' in intents_py)
ck("intents.replay_args forwards pan", '"pan": step.get("pan", 0)' in intents_py)
tools = {t["name"]: t for t in D.TOOLS}
ck("scroll schema has pan property",
   "pan" in tools["scroll"]["inputSchema"]["properties"])
ck("path schema requires points",
   tools["path"]["inputSchema"]["required"] == ["points"])
ck("path schema bounds points 2..20",
   tools["path"]["inputSchema"]["properties"]["points"]["maxItems"] ==
   C.STROKE_MAX_POINTS)
ck("circle schema requires x,y,r",
   tools["circle"]["inputSchema"]["required"] == ["x", "y", "r"])
ck("real-device smoke exists and never injects adb input",
   "adb shell input" not in smoke_py and "input keyevent" not in smoke_py)

# --- 3. step / segments / report budget ------------------------------------
ck("check_step accepts 1, 2, 40",
   ST.check_step(1) == 1 and ST.check_step(2) == 2 and ST.check_step(40) == 40)
for bad in (0, 41, 2.5, -1, float("nan"), float("inf"), True, "2"):
    ck(f"check_step rejects {bad!r}", raises(ST.check_step, bad))
ck("check_step accepts numeric-looking float 2.0", ST.check_step(2.0) == 2)
ck("check_segments accepts 8, 36, 48",
   ST.check_segments(8) == 8 and ST.check_segments(36) == 36 and
   ST.check_segments(48) == 48)
for bad in (7, 49, 0, 36.5, float("nan"), True):
    ck(f"check_segments rejects {bad!r}", raises(ST.check_segments, bad))
ck("report_count matches firmware formula (0,0)",
   ST.report_count(0, 0, 2) == 0)
ck("report_count (10,0,step2) == 5", ST.report_count(10, 0, 2) == 5)
ck("report_count (3,4,step2) == ceil(2.5)", ST.report_count(3, 4, 2) == 3)
ck("report_count (2400,0,step2) == MOVE_MAX_REPORTS",
   ST.report_count(2400, 0, 2) == C.MOVE_MAX_REPORTS)
ck("report_count scales with step",
   ST.report_count(100, 0, 1) == 2 * ST.report_count(100, 0, 2))

# --- 4. path_moves geometry ------------------------------------------------
pts3 = [[100, 100], [500, 900], [900, 100]]
m3, r3 = ST.path_moves(pts3)
ck("3-point path -> 2 moves", len(m3) == 2, str(m3))
ck("path conserves X displacement",
   sum(dx for dx, _ in m3) == round(800 / C.PIXELS_PER_HID_UNIT),
   str(sum(dx for dx, _ in m3)))
ck("path conserves Y displacement (closed in Y)",
   sum(dy for _, dy in m3) == 0)
ck("path reports > 0", r3 > 0)
ck("every move within |dx| <= MOVE_MAX_UNITS",
   all(abs(dx) <= C.MOVE_MAX_UNITS for dx, _ in m3))
ck("every move within |dy| <= MOVE_MAX_UNITS",
   all(abs(dy) <= C.MOVE_MAX_UNITS for _, dy in m3))
ck("every move within report budget",
   all(ST.report_count(dx, dy, 2) <= C.MOVE_MAX_REPORTS for dx, dy in m3))
m1, r1 = ST.path_moves(pts3, 1)
ck("step=1 roughly doubles reports vs step=2 (ceil rounding)",
   r1 > r3 and abs(r1 - 2 * r3) <= 2, f"{r1} vs {r3}")

long_pts = [[0, 0], [12000, 0]]
ml, rl = ST.path_moves(long_pts)
ck("long segment is SPLIT, not clamped", len(ml) >= 2, str(len(ml)))
ck("split conserves full displacement",
   sum(dx for dx, _ in ml) == round(12000 / C.PIXELS_PER_HID_UNIT))
ck("split keeps each move within report budget",
   all(ST.report_count(dx, dy, 2) <= C.MOVE_MAX_REPORTS for dx, dy in ml))
ck("split keeps each axis within MOVE_MAX_UNITS",
   all(abs(dx) <= C.MOVE_MAX_UNITS for dx, _ in ml))

ck("path_moves rejects identical points",
   raises(ST.path_moves, [[10, 10], [10, 10]]))
ck("path_moves rejects 1 point", raises(ST.path_moves, [[1, 2]]))
ck("path_moves rejects > CIRCLE_MAX_SEGMENTS+1 points",
   raises(ST.path_moves, [[i, i] for i in range(60)]))
ck("path_moves rejects NaN point",
   raises(ST.path_moves, [[0, 0], [float("nan"), 1]]))
ck("path_moves rejects malformed point",
   raises(ST.path_moves, [[0, 0], [1]]))
ck("path_moves rejects bad step", raises(ST.path_moves, pts3, 0))
# 20 points alternating across a huge span -> >64 split move commands.
zig = [[0 if i % 2 == 0 else 12000, 0 if i % 2 == 0 else 12000]
       for i in range(20)]
ck("path_moves enforces STROKE_MAX_COMMANDS", raises(ST.path_moves, zig))
ck("path_moves enforces STROKE_MAX_REPORTS",
   raises(ST.path_moves, [[0, 0], [30000, 0]]))

# --- 5. circle_points ------------------------------------------------------
circ = ST.circle_points(540, 1188, 120)
ck("circle default 36 -> 37 nodes (closed)", len(circ) == 37)
ck("circle first == last (exact closure)", circ[0] == circ[-1])
ck("circle radius preserved on every node",
   all(abs(math.hypot(x - 540, y - 1188) - 120) < 1e-6 for x, y in circ))
ck("circle spans all four quadrants",
   any(x > 540 for x, _ in circ) and any(x < 540 for x, _ in circ) and
   any(y > 1188 for _, y in circ) and any(y < 1188 for _, y in circ))
ck("circle segments=8 -> 9 nodes", len(ST.circle_points(1, 1, 10, 8)) == 9)
ck("circle segments=48 -> 49 nodes", len(ST.circle_points(1, 1, 10, 48)) == 49)
for bad in (0, -1):
    ck(f"circle rejects radius {bad}", raises(ST.circle_points, 1, 1, bad))
ck("circle rejects bad segments", raises(ST.circle_points, 1, 1, 10, 3))
ck("circle rejects NaN centre", raises(ST.circle_points, float("nan"), 1, 10))
mc, rc = ST.path_moves(circ)
ck("circle -> exactly 36 independent moves", len(mc) == 36, str(len(mc)))
ck("circle stroke closes back to start (sum dx,dy == 0,0)",
   sum(dx for dx, _ in mc) == 0 and sum(dy for _, dy in mc) == 0)
ck("circle reports > 0", rc > 0)
ck("circle stroke within command ceiling", len(mc) <= C.STROKE_MAX_COMMANDS)
ck("circle stroke within report ceiling", rc <= C.STROKE_MAX_REPORTS)

# --- 6. validate layer -----------------------------------------------------
ck("stroke_points accepts 2 points",
   len(V.stroke_points([[1, 2], [3, 4]])) == 2)
ck("stroke_points rejects 1 point", raises(V.stroke_points, [[1, 2]]))
ck("stroke_points rejects 21 points",
   raises(V.stroke_points, [[i, i] for i in range(21)]))
ck("stroke_points rejects non-list", raises(V.stroke_points, "abc"))
ck("stroke_points rejects malformed point",
   raises(V.stroke_points, [[1, 2], [3]]))
ck("stroke_points rejects NaN", raises(V.stroke_points, [[1, 2], [float("nan"), 3]]))
clamped = V.stroke_points([[-5, -5], [99999, 99999]])
ck("stroke_points clamps to physical display",
   clamped == [[0.0, 0.0], [C.SCREEN_W - 1, C.SCREEN_H - 1]], str(clamped))
ck("clamp_points has no 20-point cap (circle needs 37)",
   len(V.clamp_points([[i, i] for i in range(37)])) == 37)
cx, cy, cr, cn = V.circle_args(540, 1188, 120)
ck("circle_args defaults to 36 segments", (cx, cy, cr, cn) == (540, 1188, 120, 36))
ck("circle_args rejects non-positive radius", raises(V.circle_args, 1, 1, 0))
ck("circle_args clamps oversized radius",
   V.circle_args(1, 1, 99999)[2] == min(C.SCREEN_W, C.SCREEN_H))
ck("circle_args clamps segments to 8..48",
   V.circle_args(1, 1, 10, 1)[3] == 8 and V.circle_args(1, 1, 10, 999)[3] == 48)
ck("stroke_step clamps to 1..40",
   V.stroke_step(0) == 1 and V.stroke_step(999) == 40 and V.stroke_step(2) == 2)
ck("stroke_step rejects NaN", raises(V.stroke_step, float("nan")))

# --- 7. intent steps / replay ---------------------------------------------
s_path = V.intent_steps([{"action": "path",
                          "points": [[100, 200], [300, 400], [500, 200]]}])[0]
ck("intent path normalises points", s_path["points"] ==
   [[100, 200], [300, 400], [500, 200]])
ck("intent path defaults step=2", s_path["step"] == 2)
s_circle = V.intent_steps([{"action": "circle", "x": 500, "y": 500,
                            "r": 100}])[0]
ck("intent circle defaults r/segments",
   s_circle["r"] == 100 and s_circle["segments"] == 36)
s_scroll = V.intent_steps([{"action": "scroll", "amount": 5, "pan": -3}])[0]
ck("intent scroll keeps pan", s_scroll["pan"] == -3)
ck("intent scroll defaults pan=0",
   V.intent_steps([{"action": "scroll", "amount": 5}])[0]["pan"] == 0)
ck("intent rejects path with 1 point",
   raises(V.intent_steps, [{"action": "path", "points": [[1, 2]]}]))
ck("intent rejects path with 21 points",
   raises(V.intent_steps,
          [{"action": "path", "points": [[i, i] for i in range(21)]}]))
ck("intent rejects circle r=0",
   raises(V.intent_steps, [{"action": "circle", "x": 500, "y": 500, "r": 0}]))
ck("intent still rejects unknown action",
   raises(V.intent_steps, [{"action": "fly"}]))

t, pargs = IT.replay_args(s_path, 1080, 2376)
ck("replay path -> path tool", t == "path")
ck("replay path scales both axes to pixels",
   pargs["points"] == [[108.0, 475.2], [324.0, 950.4], [540.0, 475.2]],
   str(pargs["points"]))
t2, pargs2 = IT.replay_args(s_circle, 1080, 2376)
ck("replay circle -> circle tool", t2 == "circle")
ck("replay circle radius uses X units on both axes (keeps it round)",
   pargs2["r"] == 108.0 and pargs2["x"] == 540.0 and pargs2["y"] == 1188.0,
   str(pargs2))
t3, pargs3 = IT.replay_args(s_scroll, 1080, 2376)
ck("replay scroll forwards pan", t3 == "scroll" and pargs3["pan"] == -3)
saved = IT.save("gprobe-strokes", [{"action": "path", "points": [[100, 200],
                                                                 [300, 400]]},
                                   {"action": "circle", "x": 500, "y": 500,
                                    "r": 100}], "G probe")
ck("intent_save persists path + circle", len(saved["steps"]) == 2 and
   saved["steps"][0]["action"] == "path")


# --- 8. recording session: exact BLE HID command sequence ------------------
class RecordingSession(ReplyRouter):
    """Mock link that records every framed command and can fail on demand."""

    def __init__(self, fail_move_after_press: bool = False) -> None:
        super().__init__()
        self.lines: list[str] = []
        self.fail_move_after_press = fail_move_after_press
        self.seen_press = False

    async def _send(self, framed: str) -> None:
        _, _, line = framed.partition(" ")
        self.lines.append(line)
        err = (self.fail_move_after_press and self.seen_press and
               line.startswith("move "))
        if line == "press":
            self.seen_press = True
        await asyncio.sleep(0)
        self._deliver(f"{framed.split(' ', 1)[0]} "
                      f"{'err injected failure' if err else 'ok'}")


async def runtime_checks() -> None:
    sess = RecordingSession()
    a = A.Actions(sess, Pointer(sess, None), FrameSource(mock=True))

    r = await a.scroll(540, 1000, 5, -3)
    ck("actions.scroll returns both axes", r["amount"] == 5 and r["pan"] == -3)
    ck("actions.scroll emits `scroll 5 -3`", "scroll 5 -3" in sess.lines,
       str(sess.lines))
    ck("actions.scroll default pan is 0",
       (await a.scroll(1, 1, 7))["pan"] == 0 and "scroll 7 0" in sess.lines)

    sess.lines.clear()
    rp = await a.path([[200, 400], [400, 600], [600, 400]])
    ck("actions.path returns geometry",
       rp["changed"] and rp["segments"] == 2 and rp["reports"] > 0, str(rp))
    anchor = sess.lines[:sess.lines.index("press")]
    ck("actions.path anchors pointer (home + move) before pressing",
       any(l == "home" for l in anchor) and
       any(l.startswith("move ") for l in anchor), str(anchor))
    tail = sess.lines[sess.lines.index("press"):]
    ck("actions.path press precedes release",
       tail[0] == "press" and tail[-1] == "release", str(tail[:2]))
    ck("actions.path release is last command", tail[-1] == "release",
       str(tail[-4:]))
    ck("actions.path exactly `segments` atomic moves",
       len(tail) - 2 == rp["segments"] and
       all(l.startswith("move ") for l in tail[1:-1]), str(tail))
    ck("actions.path move carries calibrated step",
       all(l.endswith(f" {C.DEFAULT_SPEED}") for l in tail[1:-1]))

    sess.lines.clear()
    rcir = await a.circle(540, 1188, 120)
    ck("actions.circle returns 36 segments", rcir["segments"] == 36,
       str(rcir))
    ctail = sess.lines[sess.lines.index("press"):]
    ck("actions.circle press + 36 moves + release",
       ctail[0] == "press" and ctail[-1] == "release" and
       len(ctail) == 38, str(len(ctail)))

    failing = RecordingSession(fail_move_after_press=True)
    af = A.Actions(failing, Pointer(failing, None), FrameSource(mock=True))
    try:
        await af.path([[200, 400], [400, 600]])
        ck("injected move failure raises", False, "no exception")
    except CommandError:
        ck("injected move failure raises", True)
    ck("release still sent after a failed move",
       failing.lines[-1] == "release", str(failing.lines[-4:]))

    rt = D.Runtime()
    await rt.start()
    out = await rt._intent_run({"name": "gprobe-strokes", "dry_run": True})
    ck("intent_run dry_run translates path + circle",
       out["ok"] and len(out["executed"]) == 2 and
       out["executed"][0]["tool"] == "path" and
       out["executed"][1]["tool"] == "circle", str(out)[:300])
    await rt.close()


asyncio.run(runtime_checks())

bad = [c for c in CHECKS if not c[1]]
for name, ok, detail in CHECKS:
    print(("  PASS  " if ok else "  FAIL  ") + name +
          ("" if ok else f"  [{detail}]"))
print(f"\n{len(CHECKS) - len(bad)}/{len(CHECKS)} G-group assertions passed")
sys.exit(1 if bad else 0)
