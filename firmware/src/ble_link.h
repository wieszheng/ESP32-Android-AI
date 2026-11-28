#pragma once
// GATT peripheral: two services on ONE advertising identity.
//   0000  cmd / reply / status     - plain, for debug and simple clients
//   0010  cli_in / cli_in_nr / out - upstream esp32agent encrypted CLI link
#include <Arduino.h>
#include <stddef.h>
#include <stdint.h>

#define CMD_ORIGIN_PLAIN 'a'
#define CMD_ORIGIN_CLI 'c'

void ble_begin(const String &name);
void ble_poll();                                  // 1 s status heartbeat
void ble_reply(const String &line, char origin); // route back to the sender
void ble_status_now();                           // force one status notify
void ble_unpair();        // forget bonds + CLI pairings (upstream semantics)
void ble_unpair_cli();    // forget CLI pairings only; keep the Android HOGP bond

bool ble_connected();
uint16_t ble_mtu();
uint32_t ble_peer_count();
const uint8_t *ble_board_id();                   // 6 bytes

// Used by cli_session.cpp to push a sealed frame onto cli_out.
bool ble_cli_notify(const uint8_t *p, size_t n);
