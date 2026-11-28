// Command DSL. Semantics are kept identical to upstream
// hardware/hid_bridge/hid_bridge.ino + docs/ble-protocol.md so the computer-side
// `esp32agent` CLI / MCP tools need no change. iOS-only commands (abs, res,
// fps, stream, snap, net, ui, ...) are dropped; Android-specific ones added.
#include "command.h"
#include "config.h"
#include "ble_hid.h"
#include "ble_link.h"
#include "hid_descriptor.h"
#include "portable/pace.h"

#include <NimBLEDevice.h>
#include <string.h>

// --- SPSC queue: NimBLE host task -> Arduino loop ---------------------------
static Command queue[CMD_QUEUE];
static volatile uint8_t qHead = 0, qTail = 0;
static portMUX_TYPE qMux = portMUX_INITIALIZER_UNLOCKED;
static uint32_t commandsRun = 0, commandErrors = 0;

static uint32_t holdUntil = 0;   // `press_for MS`, 0 = none

// --- `result ID` lookback ---------------------------------------------------
struct ReplyRecord { uint32_t id; String body; };
static ReplyRecord history[REPLY_HISTORY];
static uint8_t histNext = 0;

static void historyPut(uint32_t id, const String &body) {
  history[histNext].id = id;
  history[histNext].body = body;
  histNext = (uint8_t)((histNext + 1) % REPLY_HISTORY);
}

void command_init() {
  memset(queue, 0, sizeof queue);
  for (auto &h : history) { h.id = 0; h.body = String(); }
}

bool command_push(char origin, const char *line, size_t n) {
  if (!line || n == 0 || n >= sizeof(Command::text)) return false;
  String s;
  s.concat(line, n);
  Command c{};
  memcpy(c.text, line, n);
  c.text[n] = 0;
  c.origin = origin;
  int sp = s.indexOf(' ');
  c.id = (uint32_t)(sp > 0 ? s.substring(0, sp).toInt() : 0);

  portENTER_CRITICAL(&qMux);
  uint8_t next = (uint8_t)((qHead + 1) % CMD_QUEUE);
  if (next == qTail) { portEXIT_CRITICAL(&qMux); return false; }  // full: reply is lost, caller retries
  queue[qHead] = c;
  qHead = next;
  portEXIT_CRITICAL(&qMux);
  return true;
}

bool command_pop(Command &out, uint32_t wait_ms) {
  uint32_t until = millis() + wait_ms;
  for (;;) {
    portENTER_CRITICAL(&qMux);
    if (qTail != qHead) {
      out = queue[qTail];
      qTail = (uint8_t)((qTail + 1) % CMD_QUEUE);
      portEXIT_CRITICAL(&qMux);
      return true;
    }
    portEXIT_CRITICAL(&qMux);
    if (millis() >= until) return false;
    delay(1);
  }
}

// --- Helpers ---------------------------------------------------------------
static void movePaced(long dx, long dy, int step) {
  pace_t p;
  pace_start(&p, dx, dy, step);
  int sx = 0, sy = 0;
  while (pace_next(&p, &sx, &sy)) {
    hid_mouse_move((int8_t)constrain(sx, -127, 127), (int8_t)constrain(sy, -127, 127));
    if (!ble_hid_command_ok()) return;
    delay(STEP_MS);
  }
}

struct KeyName { const char *name; uint8_t usage; };
static const KeyName kKeyNames[] = {
  {"enter", KEY_ENTER}, {"return", KEY_ENTER}, {"esc", KEY_ESC}, {"escape", KEY_ESC},
  {"tab", KEY_TAB}, {"space", 0x2C}, {"backspace", KEY_BACKSPACE}, {"bs", KEY_BACKSPACE},
  {"del", KEY_DELETE}, {"delete", KEY_DELETE}, {"home", KEY_HOME}, {"end", KEY_END},
  {"pgup", KEY_PGUP}, {"pageup", KEY_PGUP}, {"pgdn", KEY_PGDN}, {"pagedown", KEY_PGDN},
  {"left", KEY_LEFT}, {"right", KEY_RIGHT}, {"up", KEY_UP}, {"down", KEY_DOWN},
  {"menu", KEY_MENU}, {"application", KEY_MENU}, {"insert", 0x49}, {"capslock", 0x39},
  {"f1", 0x3A}, {"f2", 0x3B}, {"f3", 0x3C}, {"f4", 0x3D}, {"f5", 0x3E}, {"f6", 0x3F},
  {"f7", 0x40}, {"f8", 0x41}, {"f9", 0x42}, {"f10", 0x43}, {"f11", 0x44}, {"f12", 0x45},
  {"`", 0x35}, {"-", 0x2D}, {"=", 0x2E}, {"[", 0x2F}, {"]", 0x30}, {"\\", 0x31},
  {";", 0x33}, {"'", 0x34}, {",", 0x36}, {".", 0x37}, {"/", 0x38},
  // Android convention: a Bluetooth keyboard's ESC is BACK on most ROMs.
  {"back", KEY_ESC}
};

static uint8_t keyNameToUsage(const String &s) {
  if (s.length() == 1) {
    char c = s[0];
    if (c >= 'a' && c <= 'z') return 0x04 + (c - 'a');
    if (c >= 'A' && c <= 'Z') return 0x04 + (c - 'A');
    if (c >= '1' && c <= '9') return 0x1E + (c - '1');
    if (c == '0') return 0x27;
  }
  for (const auto &k : kKeyNames)
    if (s.equalsIgnoreCase(k.name)) return k.usage;
  return 0;
}

// "ctrl+c", "shift+a", "alt+tab", "enter", ...
static bool pressCombo(const String &combo) {
  uint8_t mods = 0;
  String key;
  int start = 0;
  while (start < (int)combo.length()) {
    int plus = combo.indexOf('+', start);
    String tok = plus < 0 ? combo.substring(start) : combo.substring(start, plus);
    tok.trim();
    if (tok.equalsIgnoreCase("ctrl") || tok.equalsIgnoreCase("control")) mods |= MOD_LCTRL;
    else if (tok.equalsIgnoreCase("shift")) mods |= MOD_LSHIFT;
    else if (tok.equalsIgnoreCase("alt")) mods |= MOD_LALT;
    else if (tok.equalsIgnoreCase("gui") || tok.equalsIgnoreCase("win") ||
             tok.equalsIgnoreCase("meta") || tok.equalsIgnoreCase("cmd")) mods |= MOD_LGUI;
    else if (tok.length()) key = tok;
    if (plus < 0) break;
    start = plus + 1;
  }
  if (!key.length()) return false;
  uint8_t u = keyNameToUsage(key);
  if (!u) return false;
  if (key.length() == 1 && key[0] >= 'A' && key[0] <= 'Z') mods |= MOD_LSHIFT;
  hid_keyboard_press(mods, u);
  delay(25);
  hid_keyboard_release_all();
  return ble_hid_command_ok();
}

static String typeText(const String &s) {
  uint32_t started = millis();
  int total = s.length(), typed = 0;
  for (; typed < total; typed++) {
    if (millis() - started >= TYPE_BUDGET_MS)
      return "err typed " + String(typed) + " of " + String(total) + ": budget";
    if (!hid_keyboard_write((uint8_t)s[typed]))
      return "err typed " + String(typed) + " of " + String(total) + ": report";
    if ((typed & 7) == 0) yield();   // keep the Wi-Fi/BLE tasks alive
  }
  return "ok";
}

static void consumerTap(uint16_t usage) {
  hid_consumer_press(usage);
  delay(40);
  hid_consumer_release();
}

// --- Command table ---------------------------------------------------------
static String runCommand(const String &body) {
  int sp = body.indexOf(' ');
  String cmd = sp < 0 ? body : body.substring(0, sp);
  String arg = sp < 0 ? String() : body.substring(sp + 1);
  cmd.trim();
  long a = 0, b = 0, c = 0;
  {
    int p1 = arg.indexOf(' ');
    String t1 = p1 < 0 ? arg : arg.substring(0, p1);
    if (t1.length()) a = t1.toInt();
    if (p1 >= 0) {
      String rest = arg.substring(p1 + 1);
      int p2 = rest.indexOf(' ');
      String t2 = p2 < 0 ? rest : rest.substring(0, p2);
      if (t2.length()) b = t2.toInt();
      if (p2 >= 0) { String t3 = rest.substring(p2 + 1); if (t3.length()) c = t3.toInt(); }
    }
  }

  if (cmd == "ping") return "ok";
  if (cmd == "pace") return "ok " + String(PACE_VERSION);
  if (cmd == "info") return "ok {\"fw\":\"" FW_VERSION "\",\"board\":\"" BOARD_ID "\"}";
  if (cmd == "heap") return "ok " + String(ESP.getFreeHeap());
  if (cmd == "diag") {
    uint32_t s, f, m; ble_hid_diag(&s, &f, &m);
    return "ok {\"sent\":" + String(s) + ",\"failed\":" + String(f) + ",\"maxMs\":" + String(m) + "}";
  }
  if (cmd == "status") { ble_status_now(); return "ok"; }

  if (cmd == "reset") {
    holdUntil = 0;
    ble_hid_release_all();
    return "ok";
  }
  if (cmd == "home") {   // slam the pointer into the top-left corner
    for (int i = 0; i < HOME_REPORTS; i++) { hid_mouse_move(-127, 0); delay(HOME_GAP_MS); }
    for (int i = 0; i < HOME_UP_REPORTS; i++) { hid_mouse_move(0, -127); delay(HOME_GAP_MS); }
    return ble_hid_command_ok() ? "ok" : "err Bluetooth HID report failed";
  }
  if (cmd == "move") {
    movePaced(a, b, (int)constrain(c ? c : STEP, 1, 40));
    return "ok";
  }
  if (cmd == "flick") {  // press -> move -> release, no pause
    hid_mouse_press(MOUSE_LEFT);
    movePaced(a, b, (int)constrain(c ? c : STEP, 1, 40));
    hid_mouse_release(MOUSE_LEFT);
    return "ok";
  }
  if (cmd == "press") { holdUntil = 0; hid_mouse_press(MOUSE_LEFT); return "ok"; }
  if (cmd == "release") { holdUntil = 0; hid_mouse_release(MOUSE_LEFT); return "ok"; }
  if (cmd == "click") {
    holdUntil = 0;
    hid_mouse_press(MOUSE_LEFT); delay(60); hid_mouse_release(MOUSE_LEFT);
    return "ok";
  }
  if (cmd == "press_for") {
    if (a < 1 || a > 60000) return "err usage: press_for MS (1..60000)";
    hid_mouse_press(MOUSE_LEFT);
    holdUntil = millis() + (uint32_t)a;
    return "ok";
  }
  if (cmd == "scroll") {
    hid_mouse_move(0, 0, (int8_t)constrain(a, -127, 127), (int8_t)constrain(b, -127, 127));
    return "ok";
  }
  if (cmd == "type") return typeText(arg);
  if (cmd == "key") return pressCombo(arg) ? "ok" : "err unknown key";

  // ---- Android-specific (not in upstream) --------------------------------
  if (cmd == "homescreen" || cmd == "homekey") { consumerTap(AC_HOME); return "ok"; }
  if (cmd == "back") { consumerTap(AC_BACK); return "ok"; }
  if (cmd == "recents") {
    // Android has no standard HID "Recent Apps" usage. Alt+Tab verified on
    // ColorOS 16 / Android 16: KEY_LEFTALT+KEY_TAB ->
    // KEY_GESTURE_TYPE_RECENT_APPS_SWITCHER (opens Overview).
    // NOTE: Overview belongs to Launcher, so mCurrentFocus looks like "home";
    // do not use focus as the oracle. See docs/p0-6-key-matrix.csv.
    return pressCombo("alt+tab") ? "ok" : "err recents unsupported";
  }
  if (cmd == "menu") { pressCombo("menu"); return "ok"; }
  if (cmd == "volup") { consumerTap(VOL_UP); return "ok"; }
  if (cmd == "voldn") { consumerTap(VOL_DOWN); return "ok"; }
  if (cmd == "mute") { consumerTap(VOL_MUTE); return "ok"; }
  if (cmd == "playpause") { consumerTap(AC_PLAY_PAUSE); return "ok"; }
  if (cmd == "wake") {
    // Measured on ColorOS 16 / Android 16 (docs/p0-6-wake.json,
    // docs/p0-6-wake-alts.json): an all-zero mouse report is DROPPED by Linux
    // hid-input - getevent sees no EV_REL at all - so the screen stays Dozing.
    // Any non-zero relative delta, or a non-volume key, does wake it.
    // Send +1 then -1 on X: two real EV_REL events reach InputReader, net
    // pointer movement is zero, and there is no button/key/navigation side
    // effect. The gap keeps the two reports from being coalesced into a single
    // zero-delta sync by the HID transport.
    hid_mouse_move(1, 0);
    delay(WAKE_GAP_MS);
    hid_mouse_move(-1, 0);
    return "ok";
  }

  if (cmd == "result") {
    uint32_t want = (uint32_t)a;
    for (const auto &h : history)
      if (h.id == want && h.body.length())
        return "ok " + String(h.id) + " " + h.body;
    return "err unknown id " + String(want);
  }
  if (cmd == "unpair") { ble_unpair(); return "ok"; }

  return "err unknown command: " + cmd;
}

// --- Public processing -----------------------------------------------------
void command_process_one(uint32_t wait_ms) {
  Command c;
  if (!command_pop(c, wait_ms)) return;
  ble_hid_command_begin();
  String line = String(c.text);
  int sp = line.indexOf(' ');
  String body = sp < 0 ? String() : line.substring(sp + 1);

  String reply = runCommand(body);
  if (!ble_hid_command_ok() && !reply.startsWith("err typed "))
    reply = "err Bluetooth HID report failed";

  historyPut(c.id, reply);
  ble_reply(String(c.id) + " " + reply, c.origin);
  commandsRun++;
  if (!reply.startsWith("ok")) commandErrors++;
  LOGF("cmd[%c] %s => %s\n", c.origin, c.text, reply.c_str());
}

void command_poll() {
  if (holdUntil && (int32_t)(millis() - holdUntil) >= 0) {
    holdUntil = 0;
    hid_mouse_release(MOUSE_LEFT);
  }
}

uint32_t command_count() { return commandsRun; }
uint32_t command_error_count() { return commandErrors; }
