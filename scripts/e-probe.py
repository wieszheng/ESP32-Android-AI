#!/usr/bin/env python3
"""E-group offline probe -- no board, no phone, no adb, no flash.

One regression gate for all four E items:

  E6  intent_* / paste_text / video_status real-device smoke + multi-line
      clipboard policy (clipboard_text allows LF/TAB/CR, type_text stays strict)
  E7  link stress script (N rounds, bond longevity, screen cycle, dual drop)
  E8  calibration drift / stale / device-change health (pure `assess`)
  E9  Windows HOGP takeover detection + actionable remedy

Everything here is either a static source guard or a pure function. The only
writes go to a throwaway ANDROID_AGENT_HOME (never docs/, never the real
calibration evidence).

    python scripts/e-probe.py
"""
from __future__ import annotations

import datetime as _dt
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# MUST precede any host.* import: config.py reads these at import time.
os.environ["ANDROID_AGENT_HOME"] = tempfile.mkdtemp(prefix="androidagent-e-probe-")
os.environ["ANDROID_AGENT_TRANSPORT"] = "mock"
os.environ["ANDROID_AGENT_SCRCPY"] = "0"

from host import config as C                 # noqa: E402
from host import validate as V               # noqa: E402
from host import calibration_health as CH    # noqa: E402
from host import hogp_guard as HG            # noqa: E402
from host import scrcpy as SC                # noqa: E402
from host.session import CommandError        # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def ck(name: str, cond, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))


def src(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def raises(fn, *args) -> bool:
    try:
        fn(*args)
        return False
    except CommandError:
        return True


validate_py = src("host/validate.py")
actions_py = src("host/actions.py")
daemon_py = src("host/daemon.py")
session_py = src("host/session.py")
scrcpy_py = src("host/scrcpy.py")
config_py = src("host/config.py")
e6_py = src("scripts/e6-tools-smoke.py")
e7_py = src("scripts/e7-link-stress.py")
e9_py = src("scripts/e9-hogp-check.py")

# Only match REAL command construction, never the docstrings that explain the
# rule ("never issues `adb shell input`"). Check the exact call shapes.
INJECT_CALLS = (
    'adb("shell", "input"', 'adb("shell","input"',
    '"shell", "input"', '"shell","input"',
    '["shell", "input"', '["input", "keyevent"',
    '"input", "keyevent"',
)

# --- E6: multi-line clipboard policy + real-device smoke --------------------
ck("E6: clipboard_text exists", "def clipboard_text(" in validate_py)
ck("E6: paste_text uses clipboard_text (not text_safety)",
   "V.clipboard_text(text)" in actions_py and
   "V.text_safety(text)" in actions_py)   # type_text keeps the strict one
ck("E6: paste_text reports line count", '"lines": raw.count(' in actions_py)
ck("E6: type_text still rejects all control chars",
   "clean = \"\".join(ch for ch in raw if 32 <= ord(ch) < 127)" in actions_py)

multiline = "第一行\n第二行\t带制表符\r\n第三行"
ck("E6: clipboard_text preserves LF/TAB/CR",
   V.clipboard_text(multiline) == multiline)
ck("E6: clipboard_text keeps long Chinese",
   V.clipboard_text("中文" * 1000) == "中文" * 1000)
ck("E6: clipboard_text keeps emoji", V.clipboard_text("🚀 ✅") == "🚀 ✅")
for label, bad in [("NUL", "a\x00b"), ("ESC", "a\x1bb"),
                   ("DEL", "a\x7fb"), ("C1", "a\x85b"),
                   ("overlong", "x" * (V.MAX_TEXT_LEN + 1))]:
    ck(f"E6: clipboard_text refuses {label}", raises(V.clipboard_text, bad))
ck("E6: text_safety still refuses LF (firmware command line)",
   raises(V.text_safety, "a\nb"))
ck("E6: plain_text still refuses non-ASCII without opt-in",
   raises(V.plain_text, "中文"))

for key in ("intent_save", "intent_show", "intent_list", "intent_export",
            "intent_import", "intent_run", "intent_delete", "history_show",
            "video_status", "type_text", "paste_text", "Device clipboard set",
            "multiline", "press_button"):
    ck(f"E6: smoke covers {key}", key in e6_py)
ck("E6: smoke never injects adb input",
   not any(p in e6_py for p in INJECT_CALLS))
ck("E6: smoke cleans up test intents in finally",
   "intent_delete" in e6_py and "finally:" in e6_py)
ck("E6: cold start waits for ready + WinRT ACL cooldown retries",
   "wait_ready" in e6_py and "start_daemon" in e6_py and "ACL" in e6_py)
ck("E6/E7: replies matched by JSON-RPC id (no stray consumption)",
   'obj.get("id") == mid' in e6_py and 'obj.get("id") == mid' in e7_py)
ck("E6: optional scrcpy server log wired through config",
   "SCRCPY_LOG_FILE" in config_py and "SCRCPY_LOG_FILE" in daemon_py)

# --- E7: link stress script --------------------------------------------------
for key in ("--rounds", "--screen-cycle", "--dual-drop", "kill_worker",
            "bond_ok", "hid_ok", "wakefulness", "link_status", "reconnects",
            "fresh worker pid"):
    ck(f"E7: stress covers {key}", key in e7_py)
ck("E7: stress is read-only on adb (no input injection)",
   not any(p in e7_py for p in INJECT_CALLS))
ck("E7: bond check reads dumpsys bluetooth_manager",
   "dumpsys" in e7_py and "bluetooth_manager" in e7_py)
ck("E7: HID check reads dumpsys input",
   "dumpsys\", \"input" in e7_py)
ck("E7: wake is a BLE HID tool, not adb", '"wake", timeout' in e7_py)
ck("E7: polls link_status instead of a blind fixed sleep",
   "wait_reconnected" in e7_py and "start_daemon" in e7_py and
   "ACL cooldown" in e7_py)

# --- E8: calibration health (pure assess) ----------------------------------
ck("E8: config exposes drift/stale thresholds",
   all(k in config_py for k in ("CALIBRATION_WARN_DELTA",
                                "CALIBRATION_DRIFT_DELTA",
                                "CALIBRATION_MAX_AGE_DAYS",
                                "CALIBRATION_META_FILE")))
ck("E8: health module is read-only w.r.t. docs evidence",
   "read-only" in src("host/calibration_health.py").lower() and
   "write_meta" in src("host/calibration_health.py") and
   "docs/calibration" in src("host/calibration_health.py"))
ck("E8: device_info + calibrate expose health",
   '"calibration": self._calibration_health()' in actions_py and
   '"health": self._calibration_health(k_measured)' in actions_py)
ck("E8: daemon surfaces hints at startup",
   "CH.startup_assess" in daemon_py and "calibration: " in daemon_py)

formal = CH.formal_calibration()
ck("E8: formal k == config PIXELS_PER_HID_UNIT",
   formal["k"] == C.PIXELS_PER_HID_UNIT)
ck("E8: formal evidence file recorded", bool(formal["evidence"]))

now = _dt.datetime(2026, 11, 28, 12, 0, 0)
base_k = C.PIXELS_PER_HID_UNIT
ok = CH.assess(k_measured=base_k + 0.001, probe=None, now=now,
               ensure_baseline=False)
warn = CH.assess(k_measured=base_k + 0.08, probe=None, now=now,
                 ensure_baseline=False)
drift = CH.assess(k_measured=base_k + 0.30, probe=None, now=now,
                  ensure_baseline=False)
ck("E8: small delta -> ok", ok["driftLevel"] == "ok", str(ok["driftLevel"]))
ck("E8: quick-check delta -> warn (different SPEED, not a failure)",
   warn["driftLevel"] == "warn" and not warn["recalibrate"],
   str(warn["driftLevel"]))
ck("E8: warn mentions --quick口径", any("--quick" in h for h in warn["hints"]))
ck("E8: large delta -> drift + recalibrate",
   drift["driftLevel"] == "drift" and drift["recalibrate"] is True)

res = CH.assess(probe={"model": "PHY110", "w": 720, "h": 1600}, now=now,
                ensure_baseline=False)
ck("E8: resolution change flagged",
   res["resolutionChanged"] is True and res["recalibrate"] is True)
ck("E8: resolution hint mentions SCREEN_W/H",
   any("SCREEN_W" in h for h in res["hints"]))

CH.write_meta(CH.make_baseline({"model": "PHY110", "w": 1080, "h": 2376}, now))
swap = CH.assess(probe={"model": "OTHER_PHONE", "w": 1080, "h": 2376},
                 now=now, ensure_baseline=False)
ck("E8: device swap flagged", swap["deviceChanged"] is True)
ck("E8: matching device not flagged",
   CH.assess(probe={"model": "PHY110", "w": 1080, "h": 2376},
             now=now, ensure_baseline=False)["deviceChanged"] is False)

CH.write_meta({"model": "PHY110", "w": 1080, "h": 2376,
               "screen": [1080, 2376], "k": base_k,
               "calibratedAt": "2020-01-01T00:00:00",
               "recordedAt": now.isoformat(timespec="seconds")})
stale = CH.assess(probe=None, now=now, ensure_baseline=False)
ck("E8: stale calibration flagged", stale["stale"] is True and
   stale["ageDays"] > C.CALIBRATION_MAX_AGE_DAYS)
ck("E8: stale triggers recalibrate", stale["recalibrate"] is True)

# ---- E8: no video stream => no silent resize / resolution mismatch ---------
# The old probe fed a decoded JPEG frame (240x320) into ScrcpySession._accept()
# to exercise the "scaled frame would mis-aim every tap" guard. The H.264 /
# ffmpeg decoder is GONE: frames are on-demand screencap in physical pixels,
# so a resolution mismatch can no longer be introduced by a video pipeline.
# Guard the NEW contract instead: control-only status, no ffmpeg, no stream.
s = SC.ScrcpySession(mock=True)
st = s.status()
ck("E8: control-only status reports no video stream",
   st.get("video") is False and st.get("ffmpeg") is None)
ck("E8: status reports the on-demand capture mode",
   st.get("mode") == C.FRAME_CAPTURE_MODE, str(st.get("mode")))
ck("E8: status keeps physical pixel resolution",
   st.get("resolution") == [C.SCREEN_W, C.SCREEN_H]
   and st.get("sourceResolution") == [C.SCREEN_W, C.SCREEN_H],
   str(st.get("resolution")))
ck("E8: no decoded frame means no resolution mismatch",
   st.get("resolutionMismatch") is False and st.get("calibrationHint") is None)
ck("E8: latest_frame() is a no-op (screencap is the only frame source)",
   s.latest_frame() is None)
ck("E8: no ffmpeg binary is required at runtime",
   SC.find_ffmpeg() is None)

# --- E9: HOGP takeover detection -------------------------------------------
base = C.BASE_UUID
healthy = [base + "0010", base + "0011", base + "0012", base + "0013",
           base + "0000", base + "0001", base + "0002", base + "0003"]
takeover = ["00001812-0000-1000-8000-00805f9b34fb",
            "0000180a-0000-1000-8000-00805f9b34fb",
            "0000180f-0000-1000-8000-00805f9b34fb"]
good = HG.diagnose(healthy, "ble")
bad = HG.diagnose(takeover, "ble")
empty = HG.diagnose([], "ble")
ck("E9: healthy GATT is clean",
   good["agentService"] is True and good["incomplete"] is False)
ck("E9: cached standard HID detected as takeover", bad["takeover"] is True)
ck("E9: takeover advises abort", HG.should_abort(bad) is True)
ck("E9: remedy mentions 忘记设备 + dongle",
   any("忘记" in x for x in bad["advice"]) and
   any("dongle" in x for x in bad["advice"]))
ck("E9: empty discovery not mislabelled",
   empty["empty"] is True and HG.should_abort(empty) is False)
ck("E9: format_advice lists missing service + chars",
   base + "0010" in HG.format_advice(bad) and
   base + "0012" in HG.format_advice(bad))
ck("E9: plain transport checks ...0000",
   HG.diagnose(healthy, "plain")["agentService"] is True)
ck("E9: connect error decoration preserves exception text",
   "TimeoutError" in HG.decorate_connect_error(TimeoutError("boom")))
ck("E9: scan error decoration mentions local_name cache",
   "local_name" in HG.decorate_scan_error(RuntimeError("x")))
for key in ("HG.inspect_client", "HG.decorate_connect_error",
            "_find_board_checked", "_warn_incomplete", "obj.hogp = diag"):
    ck(f"E9: session.py integrates {key}", key in session_py)
ck("E9: UNCACHED workaround still present",
   "BluetoothCacheMode.UNCACHED" in src("host/cli_client.py"))
ck("E9: standalone diagnostic script exists", "--offline" in e9_py and
   "diagnose" in e9_py)

# --- cleanliness ------------------------------------------------------------
try:
    C.CALIBRATION_META_FILE.unlink()
except OSError:
    pass

failed = [n for n, ok, _ in CHECKS if not ok]
for name, ok, detail in CHECKS:
    if not ok:
        print(f"FAIL: {name}" + (f" -- {detail}" if detail else ""), file=sys.stderr)
print(f"{len(CHECKS) - len(failed)}/{len(CHECKS)} E-group assertions passed")
sys.exit(1 if failed else 0)
