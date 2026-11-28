#pragma once
// ---------------------------------------------------------------------------
// esp32-wroom32e-agent — compile-time constants
//
// Derived from onehumanbeing/esp32-iphone-agent (MIT, Copyright (c) 2026 Henry
// Yuan). The iOS-only half (AirPlay receiver, Wi-Fi video, USB HID, the phone
// app's arbitration) is deliberately NOT ported. See README.md.
// ---------------------------------------------------------------------------
#include <Arduino.h>

#define FW_VERSION "0.1.0"
#define BOARD_ID "esp32-wroom32e"

// Full UUID = 6e400001-a9e8-4b1b-9c39-6d6f8a3c + 4-hex suffix (upstream
// docs/ble-protocol.md and docs/cli-protocol.md). Keeping these UUIDs means the
// upstream `esp32agent` CLI can discover the board without any change.
#define UUID_BASE "6e400001-a9e8-4b1b-9c39-6d6f8a3c"
#define UUID(s) UUID_BASE s

#define SVC_PLAIN UUID("0000")   // cmd / reply / status (plain, debug-friendly)
#define SVC_CLI   UUID("0010")   // cli_in / cli_in_nr / cli_out (encrypted)

// Command transport
#define CMD_MAX 256              // max bytes of one "<id> <command>" line
#define CMD_QUEUE 8              // pending commands (NimBLE host task -> loop)
#define REPLY_HISTORY 8          // `result ID` lookback
#define STATUS_CAP 896           // keep the heartbeat inside one MTU

// P0-9 firmware-side input bounds (mirror host/validate.py policy). The host
// already clamps coordinates, but a plain/CLI central is untrusted: a garbage
// `move 2000000000 0` used to make pace.c schedule ~1e9 reports at 8 ms each
// and block loop() forever.
#define MOVE_MAX_UNITS 4096L     // |dx| / |dy| per move, in HID units
#define MOVE_MAX_REPORTS 1200L   // hard ceiling on reports from one move
#define CLI_PLAIN_CAP 96         // plain CLI notify payload (1 type byte + text)

// HID movement (upstream src/hid/pace.h, PACE_VERSION 3)
// Android's PointerVelocityControl(acceleration=3.0, lowThreshold=500) makes
// pixels-per-HID-unit nonlinear once a report's velocity rises. Measured on
// ColorOS 16 / OPPO Find X7 Ultra (docs/calibration.md):
//   STEP=2  @ 8ms -> 250 units/s, scale=1.0, d = 2.03973*N - 0.877px,
//                     R2=0.999986, repeat +-0.005, backtrack error 0.0px
//   STEP=10 @ 8ms -> 1250 units/s, k drifts 2.12..2.89 with a ~28px offset
//   STEP>=20      -> accelerated / clamped (max 40), unusable for aiming
// Upstream CLI sends "move %d 0" with no SPEED, so this default is what the
// Go pointer.go actually gets. Explicit SPEED still overrides it (1..40).
#define STEP 2                   // HID units per report, constant across a move
#define STEP_MS 8                // gap between reports; keep 8ms to stay under the acceleration threshold
// `wake` sends a +1/-1 net-zero pair of mouse reports. A single all-zero report
// is dropped by Linux hid-input (no EV_REL reaches InputReader), so it cannot
// wake a Dozing screen. The gap stops the two reports being coalesced into one
// zero-delta sync. See docs/p0-6-wake.json / docs/p0-6-wake-alts.json.
#define WAKE_GAP_MS 20
#define HOME_REPORTS 25          // -127 X reports to slam into the left edge
#define HOME_UP_REPORTS 10       // -127 Y reports (BLE build: fewer, see below)
#define HOME_GAP_MS 4            // BLE takes ~14 ms/report whatever the gap
#define TYPE_BUDGET_MS 4000      // `type` stops before the task watchdog
#define TYPE_KEY_MS 8            // keydown / keyup hold

// Android pointer note (docs/p0-checklist.md):
// Classic ESP32 has NO USB OTG, so there is no `abs` command. Android treats
// Generic Desktop absolute X/Y as a relative mouse. We therefore home the
// pointer to the top-left corner and move at a constant pace; the computer-side
// `pointer.go` calibration learns pixelsPerHidUnit from observed landings.
// Digitizer (0x0D) absolute touch is intentionally NOT enabled by default.

// Pairing
#define CLI_PAIR_WINDOW_MS 180000UL   // 3 min after boot, like upstream
#define CLI_MAX_CLIENTS 4

#ifndef DEBUG_SERIAL
#define DEBUG_SERIAL 0
#endif
#ifndef ENABLE_CLI_CRYPTO
#define ENABLE_CLI_CRYPTO 0
#endif

#if DEBUG_SERIAL
#define LOGF(...) do { Serial.printf(__VA_ARGS__); } while (0)
#define LOG(...)  do { Serial.print(__VA_ARGS__); } while (0)
#else
#define LOGF(...) do {} while (0)
#define LOG(...)  do {} while (0)
#endif

// Consumer Control usages (HID 1.11, Consumer Page 0x0C)
#define AC_HOME       0x0223
#define AC_BACK       0x0224
#define AC_FORWARD    0x0225
#define AC_SEARCH     0x0221
#define AC_PLAY_PAUSE 0x00CD
#define VOL_UP        0x00E9
#define VOL_DOWN      0x00EA
#define VOL_MUTE      0x00E2
#define AL_KEYBOARD   0x01AE   // "AL Keyboard Layout" - used as a wake poke

// Keyboard/Keypad usages (HID 1.11, page 0x07)
#define KEY_NONE      0x00
#define KEY_ESC       0x29
#define KEY_TAB       0x2B
#define KEY_ENTER     0x28
#define KEY_BACKSPACE 0x2A
#define KEY_DELETE    0x4C
#define KEY_MENU      0x65    // Keyboard Application -> Android KEYCODE_MENU
#define KEY_HOME      0x4A
#define KEY_END       0x4D
#define KEY_PGUP      0x4B
#define KEY_PGDN      0x4E
#define KEY_LEFT      0x50
#define KEY_RIGHT     0x4F
#define KEY_UP        0x52
#define KEY_DOWN      0x51

// Modifier bits for the keyboard report's first byte
#define MOD_LCTRL 0x01
#define MOD_LSHIFT 0x02
#define MOD_LALT 0x04
#define MOD_LGUI 0x08
#define MOD_RCTRL 0x10
#define MOD_RSHIFT 0x20
#define MOD_RALT 0x40
#define MOD_RGUI 0x80
