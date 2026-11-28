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
  // NimBLE-Arduino 2.x removed the connInfo-less overloads: onWrite(c) and
  // onWrite(c, desc) are gone, this is the only signature now. (In 1.4.x the
  // library called BOTH forms, so we had to override exactly one.)
  void onWrite(NimBLECharacteristic *c, NimBLEConnInfo &connInfo) override {
    (void)connInfo;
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
  // NimBLE-Arduino 2.x: both callbacks now receive NimBLEConnInfo& (and
  // onDisconnect additionally receives the disconnect reason). The
  // connInfo-less overloads were removed, so there is no double-call trap.
  void onConnect(NimBLEServer *srv, NimBLEConnInfo &connInfo) override {
    (void)connInfo;
    unsigned peers = srv ? srv->getConnectedCount() : 0;
    LOGF("ble: central connected (%u peer(s))\n", peers);
    // NimBLE stops advertising as soon as a central connects. The phone keeps
    // the HOGP link while the computer-side Agent attaches to the encrypted
    // ...0010 service, so advertising MUST continue while a slot is free.
    // Without this the CLI service is unreachable in the real two-peer setup
    // (P0-7). Only the last slot stops advertising. Best effort in 2.x: the
    // GAP callback can still see advertising as active (see ble_poll below),
    // so the main loop performs the authoritative once-a-second retry.
    if (peers < CONFIG_BT_NIMBLE_MAX_CONNECTIONS) NimBLEDevice::startAdvertising();
  }

  void onDisconnect(NimBLEServer *srv, NimBLEConnInfo &connInfo,
                    int reason) override {
    // NimBLE erases the peer from m_connectedPeersVec BEFORE these callbacks,
    // so this is the number of centrals that are still attached.
    unsigned left = srv ? srv->getConnectedCount() : 0;
    // 2.x exposes the handle through NimBLEConnInfo (1.4.x used a raw
    // ble_gap_conn_desc*). getConnHandle() is always valid here.
    uint16_t h = connInfo.getConnHandle();
    bool wasHid = (h != HID_CONN_NONE) && ble_hid_peer_disconnected(h);
    LOGF("ble: conn %u disconnected (reason %d, %u peer(s) left, hid=%d)\n",
         (unsigned)h, reason, left, wasHid ? 1 : 0);

    if (left == 0) {
      // Unambiguous: nobody is attached any more.
      ble_hid_disconnected();
      cli_session_reset();
    } else if (!wasHid) {
      // P0-8: the computer-side ...0010 / ...0000 central left (worker
      // reconnect, daemon restart, WinRT abort). Android's HOGP peer is STILL
      // subscribed. Do NOT call ble_hid_disconnected() here -- that used to
      // clear the global `subscribed` flag and made every later HID report
      // fail until the user manually re-paired the phone. Only drop the
      // application-layer CLI session; the next HELLO re-establishes it.
      cli_session_reset();
    }
    // else: the Android HID peer left while a computer central stays connected.
    // Its CLI session is still valid, so do not reset it.

    // A command queued on the dead link must never run after a reconnect: the
    // host deliberately does NOT replay interrupted device commands, because
    // it cannot tell whether the board already executed them.
    command_on_disconnect();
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
  // 2.x renamed setScanResponse() -> enableScanResponse().
  adv->enableScanResponse(true);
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
  // setCallbacks(cb, deleteCallbacks) defaults to true in both 1.4.x and 2.x;
  // our callbacks are static objects, so NimBLE must NOT delete them.
  server->setCallbacks(&serverCb, false);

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

  // In 2.x NimBLEService::start() is a deprecated no-op: createService()
  // registers each service and NimBLEServer::start() starts them all at once
  // (including the 0x180a/0x1812/0x180f services created by NimBLEHIDDevice).
  // advertiseOnDisconnect(true) restores the 1.4.x behaviour; we also restart
  // advertising explicitly in onConnect/onDisconnect for the two-central case.
  server->advertiseOnDisconnect(true);
  server->start();
  LOGF("ble: all services started by server->start()\n");

  cli_session_begin();
  setUpAdvertising();
  LOGF("ble: advertising as '%s'\n", boardName);
}

void ble_poll() {
  if (millis() - lastStatusAt >= 1000) {
    lastStatusAt = millis();
    sendStatus();
    // NimBLE 2.x: NimBLEAdvertising::start() returns immediately while
    // ble_gap_adv_active() is still true, which is exactly the state during
    // BLE_GAP_EVENT_CONNECT. The onConnect restart below is therefore a no-op
    // in 2.x (1.4.x tolerated it), and the controller stops advertising right
    // after the connection completes -- leaving the board invisible to the
    // computer-side Agent for as long as Android holds the HOGP link.
    // Retry from the main loop once a second: start() is idempotent when
    // advertising is already active, and actually re-arms it once it stopped.
    // Stop advertising only when every connection slot is taken.
    if (server && server->getConnectedCount() < CONFIG_BT_NIMBLE_MAX_CONNECTIONS) {
      NimBLEDevice::startAdvertising();
    }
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

void ble_unpair_cli() {
  // Regression helper for scripts/p0-7-cli.py: clearing the CLI pairing store
  // is enough to make PAIR repeatable. Deleting the NimBLE bond database would
  // also erase Android's HOGP bond -- the phone then keeps a pairing the board
  // no longer recognises and will NOT auto-reconnect (manual re-pair needed).
  cli_session_forget_all();
  LOGF("ble: CLI pairings forgotten (bonds kept)\n");
}

void ble_unpair() {
  ble_unpair_cli();
  NimBLEDevice::deleteAllBonds();
  LOGF("ble: all bonds forgotten\n");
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
