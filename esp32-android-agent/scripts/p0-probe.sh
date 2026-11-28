#!/usr/bin/env bash
# P0 hardware probe: confirm Android sees the ESP32-S3 as a RELATIVE mouse.
# Usage: bash scripts/p0-probe.sh [adb_serial]
set -euo pipefail

SERIAL="${1:-}"
ADB=(adb)
if [[ -n "$SERIAL" ]]; then ADB=(adb -s "$SERIAL"); fi

echo "== 1. adb devices =="
"${ADB[@]}" devices -l || { echo "adb not ready"; exit 1; }

echo
echo "== 2. input devices =="
EVENTS="$("${ADB[@]}" shell getevent -i 2>/dev/null || true)"
printf '%s\n' "$EVENTS" | grep -E "add device|name:|REL_|ABS_|BTN_|bus:|vendor" || true

echo
echo "== 3. verdict =="
if printf '%s' "$EVENTS" | grep -q "ABS_MT_POSITION_X"; then
  echo "WARN  an absolute touch device is present — identify whether it is the board."
  echo "       If it is, record the ROM/Android version: absolute coordinates may be usable."
fi
if printf '%s' "$EVENTS" | grep -q "REL_X"; then
  echo "OK    relative mouse present (REL_X/REL_Y)."
  echo "      Use Home-to-Target + slow linear glide; see docs/p0-hardware-checklist.md §3-4."
else
  echo "FAIL  no REL_X/REL_Y. Re-pair the BLE HID device within 3 min of power-on."
fi

echo
echo "== 4. next manual steps =="
echo "  - send 'move 8 0' x20 and 'move 100 0' x20, compare pixels/HID-unit"
echo "  - home with 'move -127 -127' x40, confirm the pointer pins to top-left"
echo "  - verify click / longpress / drag / scroll / type / HOME / BACK / RECENTS"
echo "  - confirm FLAG_SECURE screens are black (expected, do not try to bypass)"
