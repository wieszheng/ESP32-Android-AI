// ---------------------------------------------------------------------------
// esp32-wroom32e-agent — BLE HID bridge for a computer-side Android AI Agent.
//
// The board holds no logic. It is a Bluetooth mouse + keyboard with a command
// channel; the computer-side agent (scrcpy for eyes, esp32agent CLI / MCP for
// the brain) decides every gesture. See README.md.
//
// Derived from onehumanbeing/esp32-iphone-agent (MIT, Henry Yuan).
// ---------------------------------------------------------------------------
#include <Arduino.h>
#include "config.h"
#include "ble_link.h"
#include "ble_hid.h"
#include "command.h"
#include "cli_session.h"

static String makeDeviceName() {
  uint64_t mac = ESP.getEfuseMac();
  uint8_t lo = (uint8_t)(mac & 0xFF);
  uint8_t hi = (uint8_t)((mac >> 8) & 0xFF);
  char buf[32];
  snprintf(buf, sizeof buf, "ESP32 Agent %02X%02X", hi, lo);
  return String(buf);
}

// Optional local debug channel. Windows claims HOGP devices as a system HID
// mouse and hides vendor GATT services from desktop clients, so the BLE command
// service cannot be reached from the dev machine. Typing "<id> <command>" into
// the serial monitor drives the exact same command queue instead.
#if DEBUG_SERIAL
static void pollSerialCommands() {
  static String line;
  static bool overflow = false;
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\n' || c == '\r') {
      if (line.length() && !overflow)
        command_push(CMD_ORIGIN_PLAIN, line.c_str(), line.length());
      line.clear();
      overflow = false;
    } else if (overflow || line.length() >= CMD_MAX) {
      overflow = true;
    } else {
      line += c;
    }
  }
}
#endif

void setup() {
  Serial.begin(115200);
  delay(300);
  LOGF("\n=== %s fw %s ===\n", BOARD_ID, FW_VERSION);
  LOGF("heap at boot: %u bytes, no PSRAM (classic ESP32)\n", (unsigned)ESP.getFreeHeap());

  String name = makeDeviceName();
  command_init();
  ble_begin(name);

  LOGF("ready as '%s', heap=%u\n", name.c_str(), (unsigned)ESP.getFreeHeap());
}

void loop() {
  // One command per tick: `type` may block for up to TYPE_BUDGET_MS, so this
  // keeps the queue draining without starving the BLE task (delay/yield inside
  // the typing loop feeds the scheduler).
#if DEBUG_SERIAL
  pollSerialCommands();
#endif
  command_process_one(0);
  command_poll();       // press_for deadline
  ble_hid_poll();       // idle / failed-report release, battery
  ble_poll();           // 1 s status heartbeat
  delay(1);
}
