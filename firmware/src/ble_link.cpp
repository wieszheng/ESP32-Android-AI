// GATT peripheral for the WROOM-32E board.
//
// One advertising identity carries four service UUIDs: HOGP (0x1812) + Battery
// (0x180F) from NimBLEHIDDevice, the plain 0000 service and the encrypted CLI
// 0010 service. Upstream had to rotate two advertising identities because an
// iOS app and the CLI competed for the phone; here the computer-side Agent is
// the only master, so that complexity is gone.
#include "ble_link.h"
#include "config.h"
#include "command.h"
#include "ble_hid.h"
#include "cli_session.h"

#include <NimBLEDevice.h>
#include <NimBLEHIDDevice.h>
#include <esp_system.h>
#include <string.h>

#ifndef CONFIG_BT_NIMBLE_MAX_CONNECTIONS
#define CONFIG_BT_NIMBLE_MAX_CONNECTIONS 3
#endif

static NimBLEServer *server = nullptr;
static NimBLECharacteristic *cmdChar = nullptr, *replyChar = nullptr, *statusChar = nullptr;
static NimBLECharacteristic *cliIn = nullptr, *cliInNR = nullptr, *cliOut = nullptr;
static char boardName[32] = "ESP32 Agent";
static uint32_t lastStatusAt = 0;

static const char *resetReason() {
  switch (esp_reset_reason()) {
    case ESP_RST_POWERON:   return "power-on";
    case ESP_RST_BROWNOUT:  return "brownout";
    case ESP_RST_WDT:       return "watchdog";
    case ESP_RST_PANIC:     return "crash";
    case ESP_RST_SW:        return "software";
    case ESP_RST_DEEPSLEEP: return "deepsleep";
    default:                return "other";
  }
}

static String buildStatus() {
  uint32_t sent = 0, failed = 0, maxMs = 0;
  ble_hid_diag(&sent, &failed, &maxMs);
  char buf[STATUS_CAP];
  snprintf(buf, sizeof buf,
           "{\"up\":%lu,\"heap\":%u,\"rst\":\"%s\",\"fw\":\"" FW_VERSION "\",\"board\":\"" BOARD_ID "\","
           "\"hid\":%d,\"cmd\":%u,\"err\":%u,\"rpt\":%u,\"fail\":%u,\"maxMs\":%u,"
           "\"mtu\":%u,\"peers\":%u,\"cli\":%d,\"pair\":%lu}",
           (unsigned long)millis(), (unsigned)ESP.getFreeHeap(), resetReason(),
           ble_hid_ready() ? 1 : 0, (unsigned)command_count(), (unsigned)command_error_count(),
           (unsigned)sent, (unsigned)failed, (unsigned)maxMs,
           (unsigned)ble_mtu(), (unsigned)ble_peer_count(),
           cli_session_authed() ? 1 : 0, (unsigned long)(cli_session_pair_left_ms() / 1000));
  return String(buf);
}

static void sendStatus() {
  String s = buildStatus();
  if (statusChar && server && server->getConnectedCount()) {
    statusChar->setValue((uint8_t *)s.c_str(), s.length());
    statusChar->notify();
  }
#if ENABLE_CLI_CRYPTO
  if (cli_session_authed())
    cli_session_send_ctrl('s', s.c_str(), s.length());
#endif
}

// --- GATT callbacks --------------------------------------------------------
class WriteCb : public NimBLECharacteristicCallbacks {
  // 1.4.x calls BOTH onWrite(c) and onWrite(c, desc); override only one, or a
  // command would be queued twice.
  void onWrite(NimBLECharacteristic *c) override {
    auto v = c->getValue();
    size_t n = v.length();
    const char *d = v.c_str();
    if (!d || !n) return;
    if (c == cmdChar) {
      command_push(CMD_ORIGIN_PLAIN, d, n);
    } else if (c == cliIn || c == cliInNR) {
#if ENABLE_CLI_CRYPTO
      cli_session_on_frame((const uint8_t *)d, n);
#endif
    }
  }
};
static WriteCb writeCb;

class ServerCb : public NimBLEServerCallbacks {
  void onConnect(NimBLEServer *srv) override {
    unsigned peers = srv ? srv->getConnectedCount() : 0;
    LOGF("ble: central connected (%u peer(s))\n", peers);
    // NimBLE stops advertising as soon as a central connects. The phone keeps
    // the HOGP link while the computer-side Agent attaches to the encrypted
    // ...0010 service, so advertising MUST continue while a slot is free.
    // Without this the CLI service is unreachable in the real two-peer setup
    // (P0-7). Only the last slot stops advertising.
    if (peers < CONFIG_BT_NIMBLE_MAX_CONNECTIONS) NimBLEDevice::startAdvertising();
  }
  void onDisconnect(NimBLEServer *srv) override {
    LOGF("ble: central disconnected (%u peer(s))\n", srv ? srv->getConnectedCount() : 0);
    ble_hid_disconnected();
    cli_session_reset();
    NimBLEDevice::startAdvertising();
  }
};
static ServerCb serverCb;

static void setUpAdvertising() {
  NimBLEAdvertising *adv = NimBLEDevice::getAdvertising();
  adv->setName(boardName);
  adv->setAppearance(0x03C0);   // HID Mouse (also advertises keyboard below)
  adv->addServiceUUID(NimBLEUUID((uint16_t)0x1812));  // HOGP
  adv->addServiceUUID(NimBLEUUID((uint16_t)0x180F));  // Battery
  adv->addServiceUUID(NimBLEUUID(SVC_PLAIN));
  adv->addServiceUUID(NimBLEUUID(SVC_CLI));
  adv->setScanResponse(true);
  NimBLEDevice::startAdvertising();
}

void ble_begin(const String &name) {
  strncpy(boardName, name.c_str(), sizeof boardName - 1);
  boardName[sizeof boardName - 1] = 0;

  NimBLEDevice::init(boardName);
  // HOGP requires an encrypted/bonded link on Android. Just Works + LE Secure
  // Connections; the CLI link does its own application-layer crypto.
  NimBLEDevice::setSecurityAuth(true, false, true);

  server = NimBLEDevice::createServer();
  server->setCallbacks(&serverCb);

  NimBLEService *plainSvc = server->createService(SVC_PLAIN);
  cmdChar = plainSvc->createCharacteristic(UUID("0001"),
      NIMBLE_PROPERTY::WRITE | NIMBLE_PROPERTY::WRITE_NR, CMD_MAX + 8);
  replyChar = plainSvc->createCharacteristic(UUID("0002"), NIMBLE_PROPERTY::NOTIFY);
  statusChar = plainSvc->createCharacteristic(UUID("0003"),
      NIMBLE_PROPERTY::NOTIFY | NIMBLE_PROPERTY::READ, STATUS_CAP);
  cmdChar->setCallbacks(&writeCb);
  statusChar->setValue((uint8_t *)"{}", 2);

  NimBLEService *cliSvc = server->createService(SVC_CLI);
  cliIn = cliSvc->createCharacteristic(UUID("0011"), NIMBLE_PROPERTY::WRITE, CMD_MAX + 64);
  cliInNR = cliSvc->createCharacteristic(UUID("0013"), NIMBLE_PROPERTY::WRITE_NR, CMD_MAX + 64);
  cliOut = cliSvc->createCharacteristic(UUID("0012"), NIMBLE_PROPERTY::NOTIFY, 256);
  cliIn->setCallbacks(&writeCb);
  cliInNR->setCallbacks(&writeCb);

  // Create HID services last so our own characteristics keep low handles.
  ble_hid_begin(server);

  // NimBLE-Arduino 1.4.x requires an explicit start() per service
  // (ble_gatts_add_svcs) before the server is started (ble_gatts_start).
  // ble_hid_begin() already started 0x180a/0x1812/0x180f.
  bool plainOk = plainSvc->start();
  bool cliOk = cliSvc->start();
  server->start();
  LOGF("ble: svc start plain=%d cli=%d\n", plainOk ? 1 : 0, cliOk ? 1 : 0);

  cli_session_begin();
  setUpAdvertising();
  LOGF("ble: advertising as '%s'\n", boardName);
}

void ble_poll() {
  if (millis() - lastStatusAt >= 1000) {
    lastStatusAt = millis();
    sendStatus();
  }
}

void ble_status_now() { sendStatus(); }

void ble_reply(const String &line, char origin) {
#if DEBUG_SERIAL
  // Mirror every plain-command reply to the serial monitor so the local debug
  // channel (main.cpp) and BLE writes produce visible results.
  if (origin == CMD_ORIGIN_PLAIN) Serial.println(line);
#endif
  if (origin == CMD_ORIGIN_PLAIN) {
    if (replyChar && server && server->getConnectedCount()) {
      replyChar->setValue((uint8_t *)line.c_str(), line.length());
      replyChar->notify();
    }
  } else {
#if ENABLE_CLI_CRYPTO
    cli_session_send_ctrl('r', line.c_str(), line.length());
#endif
  }
}

bool ble_cli_notify(const uint8_t *p, size_t n) {
  if (!cliOut || !server || server->getConnectedCount() == 0) return false;
  cliOut->setValue((uint8_t *)p, n);
  cliOut->notify();
  return true;
}

void ble_unpair() {
  cli_session_forget_all();
  NimBLEDevice::deleteAllBonds();
  LOGF("ble: all bonds and CLI pairings forgotten\n");
}

bool ble_connected() { return server && server->getConnectedCount() > 0; }
uint32_t ble_peer_count() { return server ? server->getConnectedCount() : 0; }
uint16_t ble_mtu() { return 247; }   // CONFIG_BT_NIMBLE_ATT_PREFERRED_MTU
const uint8_t *ble_board_id() {
  // cli_session owns the canonical id; expose a stable fallback for status.
  static uint8_t id[6] = {0};
  static bool filled = false;
  if (!filled) {
    uint64_t mac = ESP.getEfuseMac();
    for (int i = 0; i < 6; i++) id[i] = (uint8_t)(mac >> (8 * (5 - i)));
    filled = true;
  }
  return id;
}
