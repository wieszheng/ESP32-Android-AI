#pragma once
// ---------------------------------------------------------------------------
// Hand-written HID Report Descriptor.
//
// Upstream (XIAO ESP32-S3) builds this from TinyUSB's
// TUD_HID_REPORT_DESC_MOUSE / KEYBOARD / CONSUMER macros. A classic
// ESP32-WROOM-32E has NO USB OTG, so TinyUSB is unavailable. These bytes are
// the equivalent descriptor written out literally (HID 1.11).
//
// Three input reports, each prefixed with a Report ID byte:
//   ID 1  Mouse     5 bytes: [buttons][dx][dy][wheel][pan]     (relative)
//   ID 2  Keyboard  8 bytes: [modifiers][reserved][6 keycodes]
//   ID 3  Consumer  2 bytes: [usage lo][usage hi]
// ---------------------------------------------------------------------------
#include <stdint.h>

static const uint8_t kHidReportMap[] = {
  // ---- Mouse (Report ID 1) ------------------------------------------------
  0x05, 0x01,        // Usage Page (Generic Desktop)
  0x09, 0x02,        // Usage (Mouse)
  0xA1, 0x01,        // Collection (Application)
  0x85, 0x01,        //   Report ID (1)
  0x09, 0x01,        //   Usage (Pointer)
  0xA1, 0x00,        //   Collection (Physical)
  0x05, 0x09,        //     Usage Page (Button)
  0x19, 0x01,        //     Usage Minimum (Button 1)
  0x29, 0x05,        //     Usage Maximum (Button 5)
  0x15, 0x00,        //     Logical Minimum (0)
  0x25, 0x01,        //     Logical Maximum (1)
  0x75, 0x01,        //     Report Size (1)
  0x95, 0x05,        //     Report Count (5)
  0x81, 0x02,        //     Input (Data, Var, Abs)  -> 1 byte buttons
  0x75, 0x03,        //     Report Size (3)
  0x95, 0x01,        //     Report Count (1)
  0x81, 0x03,        //     Input (Const, Var, Abs) -> 3 bit padding
  0x05, 0x01,        //     Usage Page (Generic Desktop)
  0x09, 0x30,        //     Usage (X)
  0x09, 0x31,        //     Usage (Y)
  0x15, 0x81,        //     Logical Minimum (-127)
  0x25, 0x7F,        //     Logical Maximum (127)
  0x75, 0x08,        //     Report Size (8)
  0x95, 0x02,        //     Report Count (2)
  0x81, 0x06,        //     Input (Data, Var, Rel)  -> dx, dy
  0x09, 0x38,        //     Usage (Wheel)
  0x15, 0x81,        //     Logical Minimum (-127)
  0x25, 0x7F,        //     Logical Maximum (127)
  0x75, 0x08,        //     Report Size (8)
  0x95, 0x01,        //     Report Count (1)
  0x81, 0x06,        //     Input (Data, Var, Rel)  -> wheel
  0x05, 0x0C,        //     Usage Page (Consumer)
  0x0A, 0x38, 0x02,  //     Usage (AC Pan)
  0x15, 0x81,        //     Logical Minimum (-127)
  0x25, 0x7F,        //     Logical Maximum (127)
  0x75, 0x08,        //     Report Size (8)
  0x95, 0x01,        //     Report Count (1)
  0x81, 0x06,        //     Input (Data, Var, Rel)  -> pan (horizontal wheel)
  0xC0,              //   End Collection (Physical)
  0xC0,              // End Collection (Application)

  // ---- Keyboard (Report ID 2) --------------------------------------------
  0x05, 0x01,        // Usage Page (Generic Desktop)
  0x09, 0x06,        // Usage (Keyboard)
  0xA1, 0x01,        // Collection (Application)
  0x85, 0x02,        //   Report ID (2)
  0x05, 0x07,        //   Usage Page (Keyboard/Keypad)
  0x19, 0xE0,        //   Usage Minimum (Left Control)
  0x29, 0xE7,        //   Usage Maximum (Right GUI)
  0x15, 0x00,        //   Logical Minimum (0)
  0x25, 0x01,        //   Logical Maximum (1)
  0x75, 0x01,        //   Report Size (1)
  0x95, 0x08,        //   Report Count (8)
  0x81, 0x02,        //   Input (Data, Var, Abs)  -> modifier byte
  0x95, 0x01,        //   Report Count (1)
  0x75, 0x08,        //   Report Size (8)
  0x81, 0x03,        //   Input (Const, Var, Abs) -> reserved byte
  0x95, 0x06,        //   Report Count (6)
  0x75, 0x08,        //   Report Size (8)
  0x15, 0x00,        //   Logical Minimum (0)
  0x25, 0xFF,        //   Logical Maximum (255)
  0x19, 0x00,        //   Usage Minimum (0)
  0x29, 0xFF,        //   Usage Maximum (255)
  0x81, 0x00,        //   Input (Data, Array, Abs) -> 6 keycodes
  0x05, 0x08,        //   Usage Page (LEDs)
  0x19, 0x01,        //   Usage Minimum (Num Lock)
  0x29, 0x05,        //   Usage Maximum (Kana)
  0x95, 0x05,        //   Report Count (5)
  0x75, 0x01,        //   Report Size (1)
  0x91, 0x02,        //   Output (Data, Var, Abs)
  0x95, 0x01,        //   Report Count (1)
  0x75, 0x03,        //   Report Size (3)
  0x91, 0x03,        //   Output (Const, Var, Abs) -> padding
  0xC0,              // End Collection (Application)

  // ---- Consumer Control (Report ID 3) ------------------------------------
  0x05, 0x0C,        // Usage Page (Consumer)
  0x09, 0x01,        // Usage (Consumer Control)
  0xA1, 0x01,        // Collection (Application)
  0x85, 0x03,        //   Report ID (3)
  0x75, 0x10,        //   Report Size (16)
  0x95, 0x01,        //   Report Count (1)
  0x15, 0x00,        //   Logical Minimum (0)
  0x26, 0xFF, 0x03,  //   Logical Maximum (0x03FF)
  0x19, 0x00,        //   Usage Minimum (0)
  0x2A, 0x9C, 0x02,  //   Usage Maximum (0x029C)
  0x81, 0x00,        //   Input (Data, Array, Abs) -> 16-bit usage
  0xC0               // End Collection (Application)
};

enum : uint8_t {
  HID_REPORT_MOUSE = 1,
  HID_REPORT_KEYBOARD = 2,
  HID_REPORT_CONSUMER = 3
};

enum : uint8_t {
  MOUSE_LEFT = 0x01,
  MOUSE_RIGHT = 0x02,
  MOUSE_MIDDLE = 0x04
};
