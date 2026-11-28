// BLE HOGP device. Ported from upstream hardware/hid_bridge/ble_hid.cpp,
// rewritten to use only NimBLE-Arduino's public C++ API (upstream bypassed the
// wrapper with ble_gatts_notify_custom for video-grade throughput, which we do
// not need for 5-byte HID reports).
#include "ble_hid.h"
#include "config.h"
#include "hid_descriptor.h"

#include <NimBLEDevice.h>
#include <NimBLEHIDDevice.h>
#include <string>
#include <string.h>

static NimBLEServer *pServer = nullptr;
static NimBLEHIDDevice *pHid = nullptr;
static NimBLECharacteristic *inputs[3] = {nullptr, nullptr, nullptr};

static volatile bool subscribed = false;
static volatile bool failed = false;
static volatile bool releasePending = false;
static uint8_t mouseButtons = 0;
static uint8_t keys[8] = {0};
static uint32_t batteryAt = 0, lastReportAt = 0;
static uint32_t reportsSent = 0, reportsFailed = 0, reportMaxMs = 0;

// --- ASCII (US layout) -> HID keyboard usage -------------------------------
static bool asciiToHid(uint8_t c, uint8_t &usage, uint8_t &mods) {
  mods = 0;
  if (c >= 'a' && c <= 'z') { usage = 0x04 + (c - 'a'); return true; }
  if (c >= 'A' && c <= 'Z') { usage = 0x04 + (c - 'A'); mods = MOD_LSHIFT; return true; }
  if (c >= '1' && c <= '9') { usage = 0x1E + (c - '1'); return true; }
  if (c == '0') { usage = 0x27; return true; }

  struct Punct { char c; uint8_t u; uint8_t m; };
  static const Punct tab[] = {
    {' ', 0x2C, 0}, {'!', 0x1E, MOD_LSHIFT}, {'"', 0x34, MOD_LSHIFT},
    {'#', 0x20, MOD_LSHIFT}, {'$', 0x21, MOD_LSHIFT}, {'%', 0x22, MOD_LSHIFT},
    {'&', 0x24, MOD_LSHIFT}, {'\'', 0x34, 0}, {'(', 0x26, MOD_LSHIFT},
    {')', 0x27, MOD_LSHIFT}, {'*', 0x25, MOD_LSHIFT}, {'+', 0x2E, MOD_LSHIFT},
    {',', 0x36, 0}, {'-', 0x2D, 0}, {'.', 0x37, 0}, {'/', 0x38, 0},
    {':', 0x33, MOD_LSHIFT}, {';', 0x33, 0}, {'<', 0x36, MOD_LSHIFT},
    {'=', 0x2E, 0}, {'>', 0x37, MOD_LSHIFT}, {'?', 0x38, MOD_LSHIFT},
    {'@', 0x1F, MOD_LSHIFT}, {'[', 0x2F, 0}, {'\\', 0x31, 0},
    {']', 0x30, 0}, {'^', 0x23, MOD_LSHIFT}, {'_', 0x2D, MOD_LSHIFT},
    {'`', 0x35, 0}, {'{', 0x2F, MOD_LSHIFT}, {'|', 0x31, MOD_LSHIFT},
    {'}', 0x30, MOD_LSHIFT}, {'~', 0x35, MOD_LSHIFT},
    {'\n', KEY_ENTER, 0}, {'\t', KEY_TAB, 0}, {'\b', KEY_BACKSPACE, 0}
  };
  for (const auto &p : tab) {
    if ((uint8_t)p.c == c) { usage = p.u; mods = p.m; return true; }
  }
  return false;
}

// --- Report transport ------------------------------------------------------
static void send(uint8_t id, uint8_t *data, size_t len) {
  if (failed) return;
  NimBLECharacteristic *c = (id >= 1 && id <= 3) ? inputs[id - 1] : nullptr;
  if (!c || !pServer || !subscribed || pServer->getConnectedCount() == 0) {
    failed = releasePending = true;
    reportsFailed++;
    return;
  }
  uint32_t start = millis();
  c->setValue(data, len);
  c->notify();
  uint32_t took = millis() - start;
  reportsSent++;
  lastReportAt = millis();
  if (took > reportMaxMs) reportMaxMs = took;
}

class HidSubscription : public NimBLECharacteristicCallbacks {
  // NimBLE-Arduino 1.4.x (Arduino-ESP32 3.x / IDF 5.x) uses the legacy
  // ble_gap_conn_desc* callback signature; 2.x uses NimBLEConnInfo&.
  void onSubscribe(NimBLECharacteristic *, ble_gap_conn_desc *desc, uint16_t sub) override {
    subscribed = (sub & 1) != 0;
    LOGF("hid: %s by conn %u\n", subscribed ? "subscribed" : "unsubscribed",
         desc ? desc->conn_handle : 0);
  }
};
static HidSubscription hidSubscription;

static void resetReports() {
  uint8_t zero[8] = {0};
  if (inputs[0]) inputs[0]->setValue(zero, 5);
  if (inputs[1]) inputs[1]->setValue(zero, 8);
  if (inputs[2]) inputs[2]->setValue(zero, 2);
}

void ble_hid_begin(NimBLEServer *server) {
  pServer = server;
  pHid = new NimBLEHIDDevice(server);
  // 1.4.x method names: reportMap / manufacturer / pnp / hidInfo / inputReport.
  // (2.x renamed them to setReportMap / setManufacturer / ...; see PORTING.md.)
  pHid->reportMap(const_cast<uint8_t *>(kHidReportMap), sizeof(kHidReportMap));
  pHid->manufacturer(std::string("ESP32 Android Agent"));
  pHid->pnp(2, 0x303a, 0x1001, 0x0101);
  pHid->hidInfo(0, 3);
  inputs[0] = pHid->inputReport(HID_REPORT_MOUSE);
  inputs[1] = pHid->inputReport(HID_REPORT_KEYBOARD);
  inputs[2] = pHid->inputReport(HID_REPORT_CONSUMER);
  resetReports();
  if (inputs[0]) inputs[0]->setCallbacks(&hidSubscription);
  // A classic WROOM-32E has no battery; report full so Android does not pop a
  // "Bluetooth mouse battery low" notification.
  pHid->setBatteryLevel(100);
  NimBLECharacteristic *output = pHid->outputReport(HID_REPORT_KEYBOARD);
  if (output) { uint8_t zero = 0; output->setValue(&zero, 1); }
  // In 1.4.x every service must be registered explicitly (ble_gatts_add_svcs);
  // server->start() alone only calls ble_gatts_start().
  pHid->startServices();
  batteryAt = millis();
  LOGF("hid: HOGP ready, report map %u bytes\n", (unsigned)sizeof(kHidReportMap));
}

void ble_hid_disconnected() {
  subscribed = false;
  // A lost link must never leave a button held on the phone.
  ble_hid_release_all();
}

void ble_hid_release_all() {
  uint8_t zero[8] = {0};
  failed = false;                 // allow the release reports to go out
  mouseButtons = 0;
  memset(keys, 0, sizeof keys);
  if (inputs[0]) { inputs[0]->setValue(zero, 5); inputs[0]->notify(); }
  if (inputs[1]) { inputs[1]->setValue(zero, 8); inputs[1]->notify(); }
  if (inputs[2]) { inputs[2]->setValue(zero, 2); inputs[2]->notify(); }
  releasePending = false;
  failed = false;
}

void ble_hid_poll() {
  uint32_t now = millis();
  if (pHid && now - batteryAt >= 30000) {
    pHid->setBatteryLevel(100);
    batteryAt = now;
  }
  if (!ble_hid_ready()) return;
  bool idleHeld = (mouseButtons || keys[0] || keys[2]) && (now - lastReportAt >= 5000);
  if (releasePending || idleHeld) {
    uint8_t zero[8] = {0};
    bool prevFailed = failed;
    failed = false;
    send(HID_REPORT_MOUSE, zero, 5);
    send(HID_REPORT_KEYBOARD, zero, 8);
    send(HID_REPORT_CONSUMER, zero, 2);
    if (!failed) {
      mouseButtons = 0;
      memset(keys, 0, sizeof keys);
      releasePending = false;
      LOGF("hid: inputs released%s\n", prevFailed ? " after report failure" : "");
    } else {
      releasePending = true;
      failed = prevFailed;
    }
  }
}

bool ble_hid_ready() { return subscribed && pServer && pServer->getConnectedCount() > 0; }
void ble_hid_command_begin() { failed = false; }
bool ble_hid_command_ok() {
  if (failed) releasePending = true;
  return !failed;
}

// --- Mouse -----------------------------------------------------------------
void hid_mouse_move(int8_t dx, int8_t dy, int8_t wheel, int8_t pan) {
  uint8_t r[5] = {mouseButtons, (uint8_t)dx, (uint8_t)dy, (uint8_t)wheel, (uint8_t)pan};
  send(HID_REPORT_MOUSE, r, sizeof r);
}
void hid_mouse_press(uint8_t buttons) { mouseButtons |= buttons; hid_mouse_move(0, 0); }
void hid_mouse_release(uint8_t buttons) { mouseButtons &= (uint8_t)~buttons; hid_mouse_move(0, 0); }

// --- Keyboard --------------------------------------------------------------
void hid_keyboard_press(uint8_t mods, uint8_t u1, uint8_t u2, uint8_t u3) {
  uint8_t r[8] = {mods, 0, u1, u2, u3, 0, 0, 0};
  memcpy(keys, r, sizeof r);
  send(HID_REPORT_KEYBOARD, r, sizeof r);
}
void hid_keyboard_release_all() {
  uint8_t r[8] = {0};
  memcpy(keys, r, sizeof r);
  send(HID_REPORT_KEYBOARD, r, sizeof r);
}
bool hid_keyboard_write(uint8_t ascii) {
  if (ascii >= 128) { failed = true; return false; }
  uint8_t usage = 0, mods = 0;
  if (!asciiToHid(ascii, usage, mods)) return false;   // silently skip unsupported
  hid_keyboard_press(mods, usage);
  if (!ble_hid_command_ok()) return false;             // keydown never arrived
  delay(TYPE_KEY_MS);
  hid_keyboard_release_all();                          // if this fails, poll() releases
  delay(TYPE_KEY_MS);
  return true;
}

// --- Consumer --------------------------------------------------------------
void hid_consumer_press(uint16_t usage) {
  uint8_t r[2] = {(uint8_t)(usage & 0xFF), (uint8_t)(usage >> 8)};
  send(HID_REPORT_CONSUMER, r, sizeof r);
}
void hid_consumer_release() { hid_consumer_press(0); }

void ble_hid_diag(uint32_t *sent, uint32_t *failedReports, uint32_t *maxWaitMs) {
  *sent = reportsSent;
  *failedReports = reportsFailed;
  *maxWaitMs = reportMaxMs;
  reportMaxMs = 0;
}
