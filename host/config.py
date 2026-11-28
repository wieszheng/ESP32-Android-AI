"""P1 host runtime configuration.

Every constant that was measured on real hardware during P0 lives here, so
actions / pointer never hard-code magic numbers. Provenance:

  * docs/calibration.md   -- d(px) = 2.03973*N - 0.877, Span{530,1166}
  * docs/protocol.md      -- command DSL, SPEED default 2, wake semantics
  * docs/daemon-protocol.md -- MCP/daemon Request/Response contract
"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# --- tools / paths -----------------------------------------------------------
ADB = Path(os.environ.get(
    "ANDROID_AGENT_ADB", str(ROOT / "tools" / "platform-tools" / "adb.exe")))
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
