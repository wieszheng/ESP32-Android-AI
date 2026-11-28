#!/usr/bin/env bash
# Android-side P0 probe (adb). Read-only: never injects input.
#   ./scripts/p0-probe.sh [devices|pointer|keys|bluetooth|all]
set -u
ADB="${ADB:-adb}"
# Fall back to the workspace-local platform-tools installed during P0 setup
# (user PATH changes only take effect in newly opened shells).
if ! command -v "$ADB" >/dev/null 2>&1; then
  CAND="$(cd "$(dirname "$0")/../../tools/platform-tools" 2>/dev/null && pwd)/adb.exe"
  [ -x "$CAND" ] && ADB="$CAND"
fi
WHAT="${1:-all}"

need_adb() {
  if ! "$ADB" get-state >/dev/null 2>&1; then
    echo "ERROR: no adb device. Enable USB debugging and authorize this computer." >&2
    exit 1
  fi
}

devices() {
  echo "=== device ==="
  "$ADB" shell getprop ro.product.model
  "$ADB" shell getprop ro.build.version.release
  "$ADB" shell getprop ro.build.display.id
  echo
  echo "=== getevent -il (input devices) ==="
  "$ADB" shell getevent -il 2>/dev/null | sed -n '1,220p'
}

pointer() {
  echo "=== input devices (dumpsys input) ==="
  "$ADB" shell dumpsys input 2>/dev/null | grep -iE "Device|Classes|Path|Descriptor|Keyboard|Touch|Mouse|Bluetooth|ESP32" | head -80
  echo
  echo "=== pointer / mouse related settings ==="
  for k in pointer_speed pointer_location show_touches mouse_hover; do
    printf "  %-20s " "$k"
    "$ADB" shell settings get system "$k" 2>/dev/null || echo "(n/a)"
  done
  echo
  echo "=== window policy (pointer / external input) ==="
  "$ADB" shell dumpsys window policy 2>/dev/null | grep -iE "pointer|mouse|external|keyguard" | head -30
}

bluetooth() {
  echo "=== bonded / connected Bluetooth devices ==="
  "$ADB" shell dumpsys bluetooth_manager 2>/dev/null | grep -iE "ESP32 Agent|name=|Bonded|Connected|HidDevice|InputDevice" | head -60
  echo
  echo "=== HID host state ==="
  "$ADB" shell dumpsys input 2>/dev/null | grep -iA12 "Bluetooth" | head -60
}

keys() {
  echo "=== key layout files present ==="
  "$ADB" shell ls /system/usr/keylayout/ 2>/dev/null | grep -iE "generic|bluetooth|hid|Vendor" | head -30
  echo
  echo "=== key character map ==="
  "$ADB" shell dumpsys input 2>/dev/null | grep -iE "KeyLayout|KeyCharacterMap|Configuration" | head -30
  echo
  echo "NOTE: this script is read-only. To *verify* keys, send them over BLE with"
  echo "      python scripts/ble-probe.py --cmd \"1 back\" and watch the screen."
}

need_adb
case "$WHAT" in
  devices)   devices ;;
  pointer)   pointer ;;
  bluetooth) bluetooth ;;
  keys)      keys ;;
  all)       devices; echo; pointer; echo; bluetooth; echo; keys ;;
  *) echo "usage: $0 [devices|pointer|keys|bluetooth|all]" >&2; exit 2 ;;
esac
