#pragma once
// BLE HOGP device (HID over GATT) — the board's "hands".
#include <Arduino.h>
#include <stdint.h>
#include <stddef.h>

class NimBLEServer;

void ble_hid_begin(NimBLEServer *server);
void ble_hid_disconnected();       // a central left: release everything
void ble_hid_poll();               // timed holds, idle release, battery
bool ble_hid_ready();              // an Android central subscribed to HID input
bool ble_hid_command_ok();         // no report failed since the command began
void ble_hid_command_begin();      // clear the per-command failure flag
void ble_hid_release_all();        // buttons, keys, consumer controls

void hid_mouse_move(int8_t dx, int8_t dy, int8_t wheel = 0, int8_t pan = 0);
void hid_mouse_press(uint8_t buttons);
void hid_mouse_release(uint8_t buttons);

// `mods` is a bitmask of MOD_LCTRL / MOD_LSHIFT / ... (config.h).
void hid_keyboard_press(uint8_t mods, uint8_t u1, uint8_t u2 = 0, uint8_t u3 = 0);
void hid_keyboard_release_all();
// Types one ASCII byte (keydown + keyup). False for non-ASCII or a failed report.
bool hid_keyboard_write(uint8_t ascii);

void hid_consumer_press(uint16_t usage);
void hid_consumer_release();

void ble_hid_diag(uint32_t *sent, uint32_t *failedReports, uint32_t *maxWaitMs);
