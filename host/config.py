"""P1 host runtime configuration.

Every constant that was measured on real hardware during P0 lives here, so
actions / pointer never hard-code magic numbers. Provenance:

  * docs/calibration.md   -- d(px) = 2.03973*N - 0.877, Span{530,1166}
  * docs/protocol.md      -- command DSL, SPEED default 2, wake semantics
  * docs/daemon-protocol.md -- MCP/daemon Request/Response contract
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# --- tools / paths -----------------------------------------------------------
def _adb_name() -> str:
    """platform-tools ships adb.exe on Windows and adb (no suffix) elsewhere."""
    return "adb.exe" if os.name == "nt" else "adb"


def _choose_adb(override: str | None, local: Path,
                local_exists: bool, path_hit: str | None) -> Path:
    """Pure decision, injectable so scripts/d-platform-probe.py can assert it.

    Precedence: explicit ANDROID_AGENT_ADB > project-local binary for THIS
    platform > PATH (shutil.which) > the old diagnostic path (so error messages
    still name the expected location when nothing is installed).
    """
    if override:
        return Path(override)
    if local_exists:
        return local
    if path_hit:
        return Path(path_hit)
    return local


def resolve_adb() -> Path:
    """D-1: never hard-code adb.exe on macOS / Linux.

    The old default pointed at tools/platform-tools/adb.exe everywhere. On a
    Mac with `brew install android-platform-tools` (or a downloaded darwin
    platform-tools) that path does not exist, and ScrcpySession.start() /
    FrameSource only check Path(adb).is_file() -> no frames at all, including
    the screencap fallback. Keep the Windows behaviour byte-identical.
    """
    override = os.environ.get("ANDROID_AGENT_ADB")
    local = ROOT / "tools" / "platform-tools" / _adb_name()
    return _choose_adb(override, local, local.is_file(), shutil.which("adb"))


ADB = resolve_adb()
CAPTURE_DIR = ROOT / "tools" / "p0-captures"


def agent_home() -> Path:
    """Where client_id / pair key / history / intents / memory are stored.

    Deliberately outside the repository: the pair key K is a long-lived secret
    and must never be committed. Override with ANDROID_AGENT_HOME.
    """
    base = os.environ.get("ANDROID_AGENT_HOME")
    if base:
        p = Path(base)
    elif os.name == "nt":
        p = Path(os.environ.get("APPDATA", str(ROOT / ".local"))) / "androidagent"
    else:
        p = Path(os.environ.get(
            "XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "androidagent"
    p.mkdir(parents=True, exist_ok=True)
    return p


AGENT_HOME = agent_home()
CLIENT_ID_FILE = AGENT_HOME / "client_id.bin"
PAIR_KEY_FILE = AGENT_HOME / "pair_key.bin"
HISTORY_FILE = AGENT_HOME / "history.jsonl"
INTENTS_FILE = AGENT_HOME / "intents.json"
MEMORY_FILE = AGENT_HOME / "MEMORY.md"
# E8: device/resolution baseline + last formal calibration timestamp. Kept in
# AGENT_HOME (never in docs/) so a --quick self-check cannot overwrite the
# committed calibration evidence in docs/calibration-*.csv/json.
CALIBRATION_META_FILE = AGENT_HOME / "calibration-meta.json"

# --- pointer calibration (STEP=2 linear region, docs/calibration.md) --------
PIXELS_PER_HID_UNIT = 2.03973      # k in d(px) = k*N + b
INTERCEPT_PX = -0.877              # b
SPAN_W = 530                       # full screen width in HID units
SPAN_H = 1166                      # full screen height in HID units
SCREEN_W = 1080
SCREEN_H = 2376
DEFAULT_SPEED = 2                  # STEP=2 -> 250 HID units/s, below lowThreshold=500
STEP_MS = 8
WAKE_SETTLE_S = 0.30
ACTION_SETTLE_S = 0.18
TYPE_CHUNK = 48                    # chars per `type` command (4 s firmware budget)
AIM_TOLERANCE_PX = 6.0

# --- G: continuous strokes (path / circle), mirrored from firmware ----------
# firmware/src/config.h: a single `move dx dy step` may issue at most
# MOVE_MAX_REPORTS reports (ceil(hypot/step)); |dx|/|dy| <= MOVE_MAX_UNITS.
# Upstream esp32-iphone-agent exposes `path` / `circle` only in the iOS Actor
# prompt; the host discretises them into press + N atomic moves + release.
MOVE_MAX_UNITS = 4096
MOVE_MAX_REPORTS = 1200
STEP_MIN = 1
STEP_MAX = 40
STROKE_MIN_POINTS = 2
STROKE_MAX_POINTS = 20          # upstream actor.md: 2-20 points per stroke
# A polyline edge MUST be its own `move`: the firmware paces one move as a
# straight line, so merging adjacent edges would turn a circle into a chord.
# 48 circle segments => 48 move commands; allow headroom for split long edges.
STROKE_MAX_COMMANDS = 64
STROKE_MAX_REPORTS = 6000       # ~48 s of 8 ms reports; hard ceiling per stroke
CIRCLE_MIN_SEGMENTS = 8
CIRCLE_MAX_SEGMENTS = 48
CIRCLE_DEFAULT_SEGMENTS = 36

# --- E8: calibration drift / device-change health ---------------------------
# Formal k is PIXELS_PER_HID_UNIT above (STEP=2, R2=0.999986,
# docs/calibration.md). `calibrate.py --quick` measures a DIFFERENT SPEED and
# is a link self-check only (k≈2.15), so a small delta is expected and must
# produce a warning, never a silent pass.
CALIBRATION_WARN_DELTA = float(os.environ.get(
    "ANDROID_AGENT_CALIBRATION_WARN_DELTA", "0.05"))
CALIBRATION_DRIFT_DELTA = float(os.environ.get(
    "ANDROID_AGENT_CALIBRATION_DRIFT_DELTA", "0.15"))
CALIBRATION_MAX_AGE_DAYS = float(os.environ.get(
    "ANDROID_AGENT_CALIBRATION_MAX_AGE_DAYS", "30"))
CALIBRATION_FORMAL_SOURCE = "docs/calibration.md (STEP=2, R2=0.999986)"

# --- BLE / daemon ------------------------------------------------------------
BASE_UUID = "6e400001-a9e8-4b1b-9c39-6d6f8a3c"
SVC_PLAIN = BASE_UUID + "0000"
CH_CMD = BASE_UUID + "0001"
CH_REPLY = BASE_UUID + "0002"
CH_STATUS = BASE_UUID + "0003"

PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "androidagent"
SERVER_VERSION = "0.2.0"
TRANSPORT = os.environ.get("ANDROID_AGENT_TRANSPORT", "ble")  # ble | plain | mock
BLE_TIMEOUT_S = 20.0
SCAN_TIMEOUT_S = 8.0
COMMAND_TIMEOUT_S = 8.0

# --- P0-9 boundary / P0-8 safety --------------------------------------------
CMD_MAX_BYTES = 256            # firmware/src/config.h CMD_MAX
MAX_COORD_PX = 4096            # reject absurd coordinates before clamping
MAX_TYPE_TEXT_LEN = 2000       # total chars per type_text call
MAX_KEY_LEN = 64
MAX_INTENT_STEPS = 100
MAX_INTENT_REPLAY_STEPS = 30   # how many steps one intent_run may execute
INTENT_UNIT = 1000             # intent step coordinates are 0-1000 screen units
LINK_KEEPALIVE_S = 5.0         # idle ping inside the BLE worker
# --- L1: link jitter (2026-11-29) -------------------------------------------
# The old watchdog fired `ping` every 5 s unconditionally, concurrently with
# business commands on the SAME GATT characteristic (BleSession._send has no
# lock; CryptSession.send() advances a GCM counter). A 3.0 s ping timeout --
# shorter than COMMAND_TIMEOUT_S -- turned one missed reply into a full worker
# teardown + 5 s ACL cooldown + >45 s WinRT cold start, while REPLAY=False
# (P0-8 safety) made every in-flight command fail with "NOT replayed".
# Fix: serialise all writes, probe only when idle, require N consecutive
# failures, and half-open retry in-process before declaring the link broken.
LINK_GUARD_PROBE_S = 5.0        # how often the idle watchdog wakes up
LINK_GUARD_IDLE_S = 2.0         # ...but only ping after this much true idle
LINK_GUARD_TIMEOUT_S = 8.0      # align with COMMAND_TIMEOUT_S (was 3.0 s)
LINK_GUARD_FAILS = 3            # consecutive probe failures before "broken"
LINK_GUARD_HALFOPEN_S = 0.5     # in-process retry delay before counting a fail
LINK_GUARD_RETRY_S = 1.5        # delay between failed probe rounds

# --- L2: on-demand stable frame + UI hierarchy (2026-11-29) ------------------
# The permanent 30 fps scrcpy/H.264/ffmpeg stream was REMOVED: it caused a
# cold-start race (first screenshot always fell back to screencap), 0 decoded
# frames after HOGP takeover, and a ~100 MiB ffmpeg dependency. Frames are now
# captured ON DEMAND: `adb exec-out screencap -p` repeatedly until N
# consecutive 64px grey fingerprints differ by less than the threshold.
FRAME_CAPTURE_MODE = "on-demand-stable-screencap"
FRAME_CAPTURE_MAX_SAMPLES = 12   # hard cap per screenshot (never loop forever)
STABLE_FRAME_DIFF = 1.8         # mean abs 8-bit grey delta on a 64px thumbnail
STABLE_FRAME_COUNT = 3          # consecutive similar frames required
# SOFT timeout: only enforced AFTER >= STABLE_FRAME_COUNT frames exist. On a
# slow wireless-adb link one screencap can cost ~3.7 s; an early wall-clock
# cutoff used to return stable=false from an undecidable 2-frame state and
# stalled the external Agent forever (real --live-loop, 2026-11-29).
# FRAME_CAPTURE_MAX_SAMPLES must stay >= STABLE_FRAME_COUNT.
STABLE_FRAME_TIMEOUT_S = 4.0
STABLE_POLL_S = 0.06
UI_DUMP_PATH = "/sdcard/aa_ui.xml"   # read-only uiautomator dump target
UI_DUMP_TIMEOUT_S = 20.0
FOCUS_TIMEOUT_S = 10.0

# --- L3/L4: DeviceSession + TaskRunner (2026-11-29) -------------------------
SESSION_RETRY_MAX = 3           # tool_retry() attempts per step
SESSION_RETRY_BACKOFF_S = 0.8
# A real link recovery tears down the worker, waits LINK_RELEASE_S (5 s) for
# the ACL to release, then cold-starts a fresh WinRT process (>45 s) before
# link_status reports connected again. COMMAND_TIMEOUT_S*2 (16 s) expired
# long before that, so the automatic retry never fired on hardware.
SESSION_RECOVERY_TIMEOUT_S = 90.0
ASSERT_FOCUS_POLL_S = 0.25
TASK_MAX_STEPS = 40
TASK_MAX_WALL_S = 600.0

# --- P0-2: screenshot -> action observation binding -------------------------
# An observation (see host/observations.py) expires after 60 s, is superseded
# by a newer screenshot, and is consumed by a successful input. The reference
# project forces this contract; we keep strict mode OPT-IN so the existing 26
# tools / intent replay / smoke scripts stay compatible by default. External
# Agents should pass observation_id anyway (device_status advertises the mode).
OBSERVATION_TTL_S = float(os.environ.get("ANDROID_AGENT_OBSERVATION_TTL", "60"))
OBSERVATION_STRICT = os.environ.get(
    "ANDROID_AGENT_OBSERVATION_STRICT", "0").strip().lower() in (
        "1", "true", "yes", "on")

# --- scrcpy CONTROL-ONLY clipboard (P1 batch 2, video removed 2026-11-29) ---
# The old `raw_stream=true` H.264 + ffmpeg decoder is GONE. Frames are taken
# on demand (see FRAME_CAPTURE_MODE above). What remains is scrcpy-server
# v3.3.1 started with video=false audio=false control=true: its ONE control
# socket carries SET_CLIPBOARD (data only) for paste_text. No video socket,
# no ffmpeg binary, no frame cache. See host/scrcpy.py.
SCRCPY_ENABLED = os.environ.get("ANDROID_AGENT_SCRCPY", "1").strip().lower() \
    not in ("0", "false", "no", "off")
SCRCPY_VERSION = "3.3.1"
SCRCPY_SERVER_FILE = ROOT / "tools" / "scrcpy" / "scrcpy-server-v3.3.1"
SCRCPY_DEVICE_JAR = "/data/local/tmp/scrcpy-server.jar"
SCRCPY_PORT = int(os.environ.get("ANDROID_AGENT_SCRCPY_PORT", "27183"))
# 0 = no downscale: the calibration model lives in physical pixels. Kept so
# `video_status` and p1c-probe can still assert the physical-pixel contract.
SCRCPY_MAX_SIZE = 0
# Default OFF: waking the screen is the BLE HID `wake` tool's job, never an
# adb/scrcpy side effect. Override for a headless bench run.
SCRCPY_POWER_ON = os.environ.get("ANDROID_AGENT_SCRCPY_POWER_ON", "0").strip().lower() \
    in ("1", "true", "yes", "on")
SCRCPY_CONNECT_TIMEOUT_S = 8.0
SCRCPY_CLIPBOARD_MAX_BYTES = (1 << 18) - 14   # scrcpy MESSAGE_MAX_SIZE - 14
# Optional server log (e.g. E6 smoke asserts "Device clipboard set"). Unset in
# production; never written into the repository.
SCRCPY_LOG_FILE = os.environ.get("ANDROID_AGENT_SCRCPY_LOG", "").strip() or None

# SET_CLIPBOARD (type 9) carries clipboard DATA only; the actual paste is a
# BLE HID Ctrl+V. adb/scrcpy never inject an input event.
CLIPBOARD_PASTE_KEY = "ctrl+v"
