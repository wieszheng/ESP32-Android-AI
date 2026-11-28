// Upstream CLI protocol, single-peer edition.
//
// Ported from hardware/hid_bridge/cli_link.cpp (MIT, Henry Yuan). Removed:
// Wi-Fi/TCP slot, video + audio streams, PSRAM frame buffers, multiple peer
// slots, app/CLI arbitration. Kept byte-for-byte: PAIR/HELLO/DATA frame types,
// X25519 -> HKDF-SHA256 -> AES-128-GCM, replay counters, NVS pairing store.
// That is what lets the unmodified `esp32agent` CLI connect to this board.
#include "cli_session.h"
#include "config.h"
#include "ble_link.h"
#include "command.h"
#include "portable/cli_proto.h"

#if ENABLE_CLI_CRYPTO

#include <Preferences.h>
#include <NimBLEDevice.h>
#include <esp_random.h>
#include <string.h>

// cli_proto.c asks the board for randomness.
extern "C" void cli_random(uint8_t *p, size_t n) { esp_fill_random(p, n); }

struct PairedClient { uint8_t id[CLI_ID_LEN], key[CLI_KEY_LEN]; };
struct Session {
  bool welcomed = false, authed = false;
  int client = -1;
  uint8_t c2b[16] = {0}, b2c[16] = {0};
  uint32_t rx = 0, tx = 0;
};

static Preferences prefs;
static PairedClient clients[CLI_MAX_CLIENTS];
static int clientCount = 0, nextClient = 0;
static uint8_t boardId[6] = {0};
static uint32_t bootAt = 0;
static Session sess;

static uint8_t rxText[520];
static uint8_t txPlain[600];
static uint8_t txFrame[600 + CLI_OVERHEAD + 8];

static void saveClients() {
  prefs.begin("cli", false);
  prefs.putBytes("c", clients, sizeof clients);
  prefs.putUChar("n", (uint8_t)clientCount);
  prefs.putUChar("next", (uint8_t)nextClient);
  prefs.end();
}

static int findClient(const uint8_t *id) {
  for (int i = 0; i < clientCount; i++)
    if (!memcmp(clients[i].id, id, CLI_ID_LEN)) return i;
  return -1;
}

static void plain(uint8_t type, const uint8_t *p, size_t n) {
  // P0-9: the longest built-in error is 78 bytes and this buffer used to be
  // 80 -- one byte of headroom for the type byte. Any longer future message
  // would have memcpy()'d straight past the stack frame. Bound it explicitly;
  // 1 + CLI_PLAIN_CAP still fits inside one 247-byte MTU notify.
  uint8_t out[CLI_PLAIN_CAP];
  if (n > sizeof(out) - 1) n = sizeof(out) - 1;
  out[0] = type;
  if (n) memcpy(out + 1, p, n);
  ble_cli_notify(out, n + 1);
}
static void error(const char *why) { plain(CLI_ERROR, (const uint8_t *)why, strlen(why)); }

void cli_session_begin() {
  memset(clients, 0, sizeof clients);
  bootAt = millis();
  // Base eFuse MAC, big-endian as the CLI displays it (12 hex digits).
  uint64_t mac = ESP.getEfuseMac();
  for (int i = 0; i < 6; i++) boardId[i] = (uint8_t)(mac >> (8 * (5 - i)));
  // Read-write open creates the namespace on first boot. A read-only probe
  // would log a harmless but noisy "nvs_open failed: NOT_FOUND" at every
  // cold start before any client has ever paired.
  prefs.begin("cli", false);
  // Guard getBytes() with isKey(): on a fresh board the Arduino Preferences
  // library logs "nvs_get_blob len fail: NOT_FOUND" when the key is missing.
  bool hasClients = prefs.isKey("c");
  clientCount = prefs.getUChar("n", 0);
  nextClient = prefs.getUChar("next", 0);
  if (!hasClients ||
      prefs.getBytes("c", clients, sizeof clients) != sizeof clients ||
      clientCount > CLI_MAX_CLIENTS)
    clientCount = nextClient = 0;
  prefs.end();
  LOGF("cli: %d paired client(s), board id %02X%02X%02X%02X%02X%02X, window %lu s\n",
       clientCount, boardId[0], boardId[1], boardId[2], boardId[3], boardId[4], boardId[5],
       CLI_PAIR_WINDOW_MS / 1000);
}

static void pair(const uint8_t *p, size_t n) {
  if (n != 32 + CLI_ID_LEN) return error("bad pair request");
  if (cli_session_pair_left_ms() == 0)
    return error("pairing window closed: unplug and replug the board, then pair within 3 minutes");
  uint8_t priv[32], pub[32], key[CLI_KEY_LEN];
  esp_fill_random(priv, sizeof priv);
  bool ok = cli_pair(priv, p, pub, key);
  memset(priv, 0, sizeof priv);
  if (!ok) return error("bad key");
  const uint8_t *id = p + 32;
  int i = findClient(id);
  if (i < 0) {
    i = clientCount < CLI_MAX_CLIENTS ? clientCount++ : nextClient;  // full: replace oldest
    nextClient = (i + 1) % CLI_MAX_CLIENTS;
  }
  memcpy(clients[i].id, id, CLI_ID_LEN);
  memcpy(clients[i].key, key, CLI_KEY_LEN);
  saveClients();
  uint8_t out[32 + 6 + CLI_MAC_LEN];
  memcpy(out, pub, 32);
  memcpy(out + 32, boardId, 6);
  cli_mac(key, "paired", id, CLI_ID_LEN, NULL, 0, out + 38);
  plain(CLI_PAIRED, out, sizeof out);
  LOGF("cli: paired a new client (%d total)\n", clientCount);
}

static void hello(const uint8_t *p, size_t n) {
  if (n != CLI_ID_LEN + CLI_NONCE_LEN) return error("bad hello");
  int c = findClient(p);
  if (c < 0) return error("not paired");
  uint8_t bn[CLI_NONCE_LEN], out[CLI_NONCE_LEN + 6 + CLI_MAC_LEN];
  esp_fill_random(bn, sizeof bn);
  sess.authed = false;
  if (!cli_session(clients[c].key, p + CLI_ID_LEN, bn, sess.c2b, sess.b2c)) return error("session failed");
  sess.client = c;
  sess.rx = sess.tx = 0;
  sess.welcomed = true;
  memcpy(out, bn, CLI_NONCE_LEN);
  memcpy(out + CLI_NONCE_LEN, boardId, 6);
  cli_mac(clients[c].key, "hello", p + CLI_ID_LEN, CLI_NONCE_LEN, bn, CLI_NONCE_LEN, out + CLI_NONCE_LEN + 6);
  plain(CLI_WELCOME, out, sizeof out);
}

static void data(const uint8_t *p, size_t n) {
  if (!sess.welcomed || n > sizeof(rxText) + CLI_OVERHEAD) return;
  uint32_t ctr = 0;
  int len = cli_open(sess.c2b, 'C', p, n, &ctr, rxText);
  if (len < 0) return;                 // forged, or for another session
  if (ctr != sess.rx + 1) {           // replay or lost frame: start over
    sess.authed = false;
    return;
  }
  sess.rx = ctr;
  if (!sess.authed) {
    sess.authed = true;
    sess.tx = 0;
    LOGF("cli: session up\n");
  }
  if (len > 1 && rxText[0] == 'c')
    command_push(CMD_ORIGIN_CLI, (const char *)rxText + 1, (size_t)len - 1);
}

void cli_session_on_frame(const uint8_t *p, size_t n) {
  if (!p || !n) return;
  switch (p[0]) {
    case CLI_PAIR:  return pair(p + 1, n - 1);
    case CLI_HELLO: return hello(p + 1, n - 1);
    case CLI_DATA:  return data(p, n);
  }
}

void cli_session_reset() {
  sess.welcomed = sess.authed = false;
  sess.client = -1;
  sess.rx = sess.tx = 0;
}

bool cli_session_authed() { return sess.authed; }

uint32_t cli_session_pair_left_ms() {
  uint32_t elapsed = millis() - bootAt;
  return elapsed < CLI_PAIR_WINDOW_MS ? CLI_PAIR_WINDOW_MS - elapsed : 0;
}

void cli_session_forget_all() {
  memset(clients, 0, sizeof clients);
  clientCount = nextClient = 0;
  saveClients();
  cli_session_reset();
  LOGF("cli: forgot all pairings\n");
}

bool cli_session_send_ctrl(char kind, const char *text, size_t n) {
  if (!sess.authed) return false;
  // Keep the sealed frame inside one MTU-sized notify (default 247).
  const size_t room = 220 - CLI_OVERHEAD - 1;
  if (n > room) n = room;
  txPlain[0] = (uint8_t)kind;
  memcpy(txPlain + 1, text, n);
  size_t len = cli_seal(sess.b2c, CLI_DATA, 'B', sess.tx + 1, txPlain, n + 1, txFrame);
  if (!len || !ble_cli_notify(txFrame, len)) return false;
  sess.tx++;
  return true;
}

#else  // !ENABLE_CLI_CRYPTO

void cli_session_begin() {}
void cli_session_on_frame(const uint8_t *, size_t) {}
void cli_session_reset() {}
bool cli_session_authed() { return false; }
void cli_session_forget_all() {}
uint32_t cli_session_pair_left_ms() { return 0; }
bool cli_session_send_ctrl(char, const char *, size_t) { return false; }

#endif
