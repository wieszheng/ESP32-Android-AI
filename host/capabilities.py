"""P0-3: static capability description for the `device_status` tool.

The reference project exposes its allowed actions / keys / drawing rules via a
`status` call so an external Agent can negotiate BEFORE it starts acting. This
module is pure data + one pure builder: no BLE, no adb, no file I/O.

KEY_NAMES / MODIFIERS mirror `firmware/src/command.cpp` (kKeyNames[] and
pressCombo()). `scripts/p0-status-probe.py` statically asserts the two lists
still match the firmware source, so capability negotiation cannot silently
drift away from what the board actually accepts.
"""
from __future__ import annotations

from . import config as C
from . import validate as V

# firmware/src/command.cpp :: kKeyNames[] (plus single a-z / 0-9 characters,
# handled by keyNameToUsage() before the table lookup).
KEY_NAMES = frozenset({
    "enter", "return", "esc", "escape", "tab", "space", "backspace", "bs",
    "del", "delete", "home", "end", "pgup", "pageup", "pgdn", "pagedown",
    "left", "right", "up", "down", "menu", "application", "insert",
    "capslock", "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9",
    "f10", "f11", "f12", "`", "-", "=", "[", "]", "\\", ";", "'", ",",
    ".", "/", "back",
})

# firmware/src/command.cpp :: pressCombo() modifier tokens.
MODIFIERS = frozenset({"ctrl", "control", "shift", "alt",
                       "gui", "win", "meta", "cmd"})


def build(*, tool_names: list[str], device_tools, local_tools,
          input_tools, buttons) -> dict:
    """Pure builder. Callers pass the daemon's own frozensets so this module
    can never import daemon.py (no cycle) and always describes reality."""
    return {
        "toolCount": len(tool_names),
        "deviceTools": sorted(device_tools),
        "localTools": sorted(local_tools),
        "inputActions": sorted(input_tools),
        "allowedButtons": sorted(buttons),
        "allowedKeys": sorted(KEY_NAMES),
        "allowedModifiers": sorted(MODIFIERS),
        "keyboard": {
            "singleCharacters": "a-z, 0-9 (firmware keyNameToUsage)",
            "combos": "e.g. ctrl+a, alt+tab, ctrl+v (token: [a-z0-9_+.-])",
            "asciiOnly": True,
        },
        "scroll": {
            "vertical": "Wheel lines", "horizontal": "AC Pan",
            "range": [-127, 127], "oneHidReport": True,
        },
        "strokes": {
            "pathPoints": [C.STROKE_MIN_POINTS, C.STROKE_MAX_POINTS],
            "circleSegments": [C.CIRCLE_MIN_SEGMENTS, C.CIRCLE_MAX_SEGMENTS],
            "defaultSegments": C.CIRCLE_DEFAULT_SEGMENTS,
            "stepRange": [C.STEP_MIN, C.STEP_MAX],
            "maxCommands": C.STROKE_MAX_COMMANDS,
            "maxReports": C.STROKE_MAX_REPORTS,
            "maxUnitsPerMove": C.MOVE_MAX_UNITS,
            "method": "BLE HID press + N atomic move + release",
        },
        "text": {
            "typeText": "printable ASCII only",
            "pasteText": "Unicode / Chinese / multiline via SET_CLIPBOARD (data only) + BLE HID Ctrl+V",
            "pasteKey": C.CLIPBOARD_PASTE_KEY,
            "maxChars": V.MAX_TEXT_LEN,
            "clipboardMaxBytes": C.SCRCPY_CLIPBOARD_MAX_BYTES,
        },
        "intent": {
            "unit": C.INTENT_UNIT,
            "actions": sorted(V.INTENT_ACTIONS),
            "maxSteps": C.MAX_INTENT_STEPS,
            "maxReplaySteps": C.MAX_INTENT_REPLAY_STEPS,
        },
        "observation": {
            "ttlSeconds": C.OBSERVATION_TTL_S,
            "strict": C.OBSERVATION_STRICT,
            "actionParameter": "observation_id",
        },
        "inputInjection": (
            "BLE HID reports only; adb/scrcpy are used for read-only frames, "
            "read-only dumps and clipboard DATA, never for input events"),
        "emergencyStop": "stop",
        "limits": {
            "maxCoordPx": C.MAX_COORD_PX,
            "cmdMaxBytes": C.CMD_MAX_BYTES,
            "screen": [C.SCREEN_W, C.SCREEN_H],
        },
    }
