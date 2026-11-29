#!/usr/bin/env python3
"""P0-8 disconnect safety + P0-9 firmware boundary offline probe.

No board, no phone, no flash. Two parts:

  1. Static guards -- assert the firmware still carries the P0-8/P0-9 fixes
     AND the NimBLE-Arduino 2.x migration (espressif32 8.0.0 / core 3.3.x).
     A regression here is what silently reintroduced the
     "Bluetooth HID report failed" bug whenever the computer-side worker
     reconnected in a fresh Python process, or breaks the build after the
     1.4.x -> 2.x API change.
  2. Executable model -- a small Python mirror of ble_hid.cpp +
     ble_link.cpp + command.cpp, so the two-central invariants and the input
     bounds are testable without hardware.

    python scripts/p0-89-probe.py
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "firmware" / "src"

CHECKS: list[tuple[str, bool, str]] = []


def ck(name: str, cond, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))


def read(name: str) -> str:
    return (SRC / name).read_text(encoding="utf-8")


link = read("ble_link.cpp")
hid = read("ble_hid.cpp")
command = read("command.cpp")
command_h = read("command.h")
cli = read("cli_session.cpp")
config = read("config.h")

# --- Part 1: static source guards -------------------------------------------
# NimBLE-Arduino 2.x migration guards (espressif32 8.0.0 / core 3.3.x).
ini = (ROOT / "firmware" / "platformio.ini").read_text(encoding="utf-8")
ck("platform pinned to espressif32 8.x",
   "platform = espressif32@^8.0.0" in ini)
ck("NimBLE pinned to 2.6.x",
   "h2zero/NimBLE-Arduino@^2.6.0" in ini)
ck("onDisconnect uses the 2.x NimBLEConnInfo& + reason overload",
   "onDisconnect(NimBLEServer *srv, NimBLEConnInfo &connInfo," in link and
   "int reason) override" in link)
ck("onDisconnect reads the handle via getConnHandle()",
   "uint16_t h = connInfo.getConnHandle();" in link)
ck("onConnect uses the 2.x connInfo overload",
   "onConnect(NimBLEServer *srv, NimBLEConnInfo &connInfo)" in link)
ck("onWrite uses the 2.x connInfo overload",
   "onWrite(NimBLECharacteristic *c, NimBLEConnInfo &connInfo)" in link)
ck("onSubscribe uses the 2.x connInfo overload",
   "onSubscribe(NimBLECharacteristic *c, NimBLEConnInfo &connInfo," in hid)
ck("no stale ble_gap_conn_desc* callback signatures remain",
   "ble_gap_conn_desc *" not in link and "ble_gap_conn_desc *" not in hid)
ck("static server callbacks are protected from NimBLE's delete-on-destroy",
   "setCallbacks(&serverCb, false)" in link)
ck("advertising uses 2.x enableScanResponse",
   "enableScanResponse(true)" in link and "setScanResponse(true)" not in link)
ck("advertiseOnDisconnect restored (2.x defaults to off)",
   "advertiseOnDisconnect(true)" in link)
ck("services are started once by server->start()",
   "server->start();" in link and "plainSvc->start()" not in link and
   "pHid->startServices()" not in hid)

ck("onDisconnect attributes the peer by conn_handle",
   "ble_hid_peer_disconnected(h)" in link)
ck("teardown is gated on remaining peers", "if (left == 0)" in link)
ck("CLI-only disconnect resets the CLI session, not HID",
   "} else if (!wasHid) {" in link and "cli_session_reset();" in link)
ck("onDisconnect flushes commands queued on the dead link",
   "command_on_disconnect();" in link)
ck("old unconditional teardown is gone",
   "ble_hid_disconnected();\n    cli_session_reset();\n    NimBLEDevice::startAdvertising();"
   not in link)
ck("onConnect still restarts advertising while a slot is free",
   "if (peers < CONFIG_BT_NIMBLE_MAX_CONNECTIONS) NimBLEDevice::startAdvertising();"
   in link and
   # NimBLE 2.x: the GAP onConnect restart is a no-op while adv is still
   # active; the main loop must retry once a second to keep two centrals.
   "if (server && server->getConnectedCount() < CONFIG_BT_NIMBLE_MAX_CONNECTIONS) {"
   in link and
   link.count("NimBLEDevice::startAdvertising();") >= 4)

ck("ble_hid.h declares the per-peer disconnect API",
   "bool ble_hid_peer_disconnected(uint16_t conn_handle);" in read("ble_hid.h"))
ck("HID_CONN_NONE sentinel exists (handle 0 is a real connection)",
   "#define HID_CONN_NONE 0xFFFFu" in read("ble_hid.h"))
ck("HID subscriptions are tracked per conn_handle",
   "static HidPeer hidPeers[HID_MAX_PEERS];" in hid)
ck("all three input CCCDs are watched",
   "for (int i = 0; i < 3; i++)" in hid and "setCallbacks(&hidSubscription)" in hid)
ck("HID setters use the 2.x names",
   all(k in hid for k in ("setReportMap(", "setManufacturer(", "setPnp(",
                          "setHidInfo(", "getInputReport(", "getOutputReport(")) and
   all(k not in hid for k in ("->reportMap(", "->manufacturer(", "->pnp(",
                              "->hidInfo(", "->inputReport(", "->outputReport(")))
ck("peer disconnect returns whether it owned HID",
   "return wasHid;" in hid)
ck("inputs are released only when no HID subscriber survives",
   "if (empty) ble_hid_release_all();" in hid)

ck("command.h carries the link generation", "uint8_t gen;" in command_h)
ck("command_push rejects control characters",
   "ch < 32 || ch == 127" in command)
ck("command_on_disconnect bumps the generation and flushes",
   "linkGeneration = (uint8_t)(linkGeneration + 1);" in command and
   "qHead = 0;" in command and "qTail = 0;" in command and
   "qHead = qTail = 0;" not in command)   # GCC 14 -Wvolatile
ck("command_process_one drops stale commands",
   "c.gen != linkGeneration" in command)
ck("strict integer parsing replaces silent toInt()",
   "static bool argNumber(" in command and command.count(".toInt()") == 1,
   f"toInt count={command.count('.toInt()')} (only the id prefix may keep it)")
ck("move report budget is enforced",
   "moveWithinBudget(a, b, (int)c)" in command)
ck("move/flick validate args before pressing",
   "if (!moveArgs(tok, a, b, c)) return \"err bad numeric argument\";" in command)
ck("plain() bounds its stack buffer",
   "uint8_t out[CLI_PLAIN_CAP];" in cli and
   "if (n > sizeof(out) - 1) n = sizeof(out) - 1;" in cli)
ck("config.h holds all three new bounds",
   all(k in config for k in ("MOVE_MAX_UNITS", "MOVE_MAX_REPORTS", "CLI_PLAIN_CAP")))

# --- Part 2: executable model of the disconnect policy ---------------------
HID_CONN_NONE = 0xFFFF
MAX_PEERS = 3
MOVE_MAX_UNITS = 4096
MOVE_MAX_REPORTS = 1200
CLI_PLAIN_CAP = 96


class Board:
    """Mirror of ble_hid.cpp + ble_link.cpp + command.cpp state."""

    def __init__(self) -> None:
        self.peers: list[list[int]] = []   # [conn_handle, report bitmask]
        self.subscribed = False
        self.cli_session = False
        self.gen = 0
        self.queue: list[tuple[int, str]] = []
        self.hold_until = 0
        self.released = 0

    def _recompute(self) -> None:
        self.subscribed = any(mask for _, mask in self.peers)

    def subscribe(self, h: int, bit: int, on: bool = True) -> None:
        for p in self.peers:
            if p[0] == h:
                p[1] |= bit if on else 0
                if not on:
                    p[1] &= ~bit
                    if not p[1]:
                        self.peers.remove(p)
                self._recompute()
                return
        if on and len(self.peers) < MAX_PEERS:
            self.peers.append([h, bit])
            self._recompute()

    def release_all(self) -> None:
        self.released += 1

    def full_teardown(self) -> None:
        self.peers.clear()
        self.subscribed = False
        self.release_all()

    def hello(self) -> None:
        self.cli_session = True

    def push(self, text: str) -> None:
        self.queue.append((self.gen, text))

    def pop_raw(self):
        return self.queue.pop(0) if self.queue else None

    def accept(self, item) -> bool:
        return item is not None and item[0] == self.gen

    def disconnect(self, h: int, left: int) -> bool:
        was_hid = False
        for p in list(self.peers):
            if p[0] == h:
                was_hid = p[1] != 0
                self.peers.remove(p)
        self._recompute()
        empty = not self.subscribed
        if empty:
            self.release_all()
        if left == 0:
            self.full_teardown()
            self.cli_session = False
        elif not was_hid:
            self.cli_session = False
        # command_on_disconnect()
        self.gen += 1
        self.queue.clear()
        self.hold_until = 0
        return was_hid


b = Board()
b.subscribe(0, 1)          # phone: mouse
b.subscribe(0, 2)          # phone: keyboard
b.subscribe(0, 4)          # phone: consumer
b.hello()
ck("phone HOGP subscription makes HID ready", b.subscribed and b.cli_session)

b.push("1 tap")
was = b.disconnect(1, left=1)          # computer CLI worker leaves
ck("CLI disconnect is not attributed to HID", was is False)
ck("P0-8: CLI disconnect keeps Android HID subscribed", b.subscribed is True,
   "the original bug cleared this global bool")
ck("P0-8: CLI disconnect does not release held inputs", b.released == 0)
ck("CLI disconnect drops the CLI session", b.cli_session is False)
ck("queued command from the dead link is flushed", b.pop_raw() is None)

b.push("2 tap")
ck("command pushed on the new generation still runs",
   b.accept(b.pop_raw()) is True)

# A command already popped when the link dies must be refused after the bump.
b2 = Board()
b2.subscribe(0, 1)
b2.push("3 tap")
raw = b2.pop_raw()
b2.disconnect(1, left=1)
ck("in-flight command from the dead link is refused",
   raw is not None and not b2.accept(raw))
b2.push("4 tap")
ck("commands pushed after reconnect are accepted", b2.accept(b2.pop_raw()))

# The Android HID peer leaving must NOT invalidate the surviving CLI session.
b3 = Board()
b3.subscribe(0, 1)
b3.hello()
was = b3.disconnect(0, left=1)
ck("HID disconnect is attributed to HID", was is True)
ck("HID disconnect clears the subscription", b3.subscribed is False)
ck("HID disconnect releases held inputs", b3.released >= 1)
ck("HID disconnect keeps the surviving CLI session", b3.cli_session is True)

# Two HID subscribers (phone + a desktop that claimed HOGP): losing one is safe.
b4 = Board()
b4.subscribe(0, 1)
b4.subscribe(2, 1)
ck("two HID subscribers both tracked", b4.subscribed and len(b4.peers) == 2)
b4.disconnect(2, left=1)
ck("losing one HID subscriber keeps the other", b4.subscribed is True)
b4.disconnect(0, left=0)
ck("last peer leaving performs full teardown",
   b4.subscribed is False and b4.cli_session is False)

# --- Part 3: executable model of the P0-9 boundaries -----------------------
def arg_number(token: str, default: int, lo: int, hi: int):
    if token == "":
        return default
    body = token[1:] if token[0] in "+-" else token
    if not body or not body.isascii() or not body.isdigit():
        return None
    value = int(token)
    if value < lo or value > hi:
        return None
    return value


def move_within_budget(dx: int, dy: int, step: int) -> bool:
    n = math.ceil(math.hypot(dx, dy) / step) if step > 0 else 0
    return n <= MOVE_MAX_REPORTS


ck("strict parser: plain integer", arg_number("12", 0, -4096, 4096) == 12)
ck("strict parser: empty token uses default",
   arg_number("", 2, 1, 40) == 2)
ck("strict parser: negative integer", arg_number("-130", 0, -4096, 4096) == -130)
ck("strict parser: rejects 'abc' (old toInt() -> 0)",
   arg_number("abc", 0, -4096, 4096) is None)
ck("strict parser: rejects '1e3'", arg_number("1e3", 0, -4096, 4096) is None)
ck("strict parser: rejects trailing junk", arg_number("12abc", 0, -4096, 4096) is None)
ck("strict parser: rejects double sign", arg_number("--5", 0, -4096, 4096) is None)
ck("strict parser: rejects out-of-range move delta",
   arg_number("5000", 0, -MOVE_MAX_UNITS, MOVE_MAX_UNITS) is None)
ck("strict parser: rejects out-of-range scroll",
   arg_number("-130", 0, -127, 127) is None)
ck("strict parser: rejects > LONG_MAX result id",
   arg_number("2147483648", 0, 0, 2147483647) is None)
ck("move budget: normal calibration move fits",
   move_within_budget(200, 0, 2))
ck("move budget: full-screen diagonal at STEP=2 fits",
   move_within_budget(1166, 1166, 2))
ck("move budget: absurd delta is refused (pace.c runaway)",
   not move_within_budget(2000000000, 0, 2))
ck("move budget: 4096+4096 at STEP=1 is refused",
   not move_within_budget(4096, 4096, 1))
ck("plain() clamp: longest error (78 B) fits with headroom",
   1 + min(78, CLI_PLAIN_CAP - 1) <= CLI_PLAIN_CAP)
ck("plain() clamp: oversized payload cannot overflow",
   1 + min(10000, CLI_PLAIN_CAP - 1) <= CLI_PLAIN_CAP)


def line_ok(line: str) -> bool:
    return len(line) < 256 and all(32 <= ord(ch) != 127 for ch in line)


ck("command line: NUL/newline control chars rejected", not line_ok("1 tap\n2 unpair"))
ck("command line: normal command accepted", line_ok("1 move 200 0 2"))
ck("command line: 255 bytes fits the 256-byte buffer", line_ok("1 " + "x" * 253))
ck("command line: 256 bytes is rejected", not line_ok("1 " + "x" * 254))

# --- Part 1b: plain GATT channel + reconnect regression guards --------------
# A trailing '\n' was once appended to every ...0000 write; P0-9 then rejected
# it as a control character and silently dropped the command. The 2.x / WinRT
# hard-kill race also needs an ACL release cooldown before a fresh worker.
session_py = (ROOT / "host" / "session.py").read_text(encoding="utf-8")
resilience_py = (ROOT / "host" / "resilience.py").read_text(encoding="utf-8")
smoke_py = (ROOT / "scripts" / "p1-reconnect-smoke.py").read_text(encoding="utf-8")

ck("plain GATT write is NOT newline-terminated",
   "C.CH_CMD, framed.encode(\"utf-8\"), response=True" in session_py and
   "(framed + \"\\n\")" not in session_py)
ck("firmware strips at most one trailing CR/LF from a GATT line",
   "line[n - 1] == '\\n'" in command and
   "line[n - 1] == '\\r'" in command)
ck("firmware still rejects embedded control chars",
   "if (ch < 32 || ch == 127)" in command)
ck("rejected control chars are logged instead of silently dropped",
   "cmd: reject control" in command)
ck("background recovery enforces a WinRT ACL-release cooldown",
   "LINK_RELEASE_S" in resilience_py and
   "acl_cooldown_s = LINK_RELEASE_S" in resilience_py and
   "_recovery_delay" in resilience_py)
ck("cooldown is paid ONLY by the background loop, never a tool call",
   "TOOL_CALL_RECOVERY_WAIT_S = 0.0" in resilience_py and
   "instant_reconnect" in resilience_py and
   "_reconnect_loop" in resilience_py)
ck("recovery never gives up (RECOVERY_FOREVER, no exhausted assignment)",
   "RECOVERY_FOREVER = True" in resilience_py and
   "while RECOVERY_FOREVER and self.state.auto_reconnect:" in resilience_py and
   'self.state.last_error = (f"reconnect exhausted' not in resilience_py)
ck("reconnect smoke defaults to ble and keeps the real identity home",
   'default="ble"' in smoke_py and
   'if a.transport == "plain":' in smoke_py)

# --- Part 1c: unpair semantics split (B group) ------------------------------
# `unpair` used to always deleteAllBonds(), which also erased Android's HOGP
# bond and forced a manual re-pair after every P0-7 run. The split keeps the
# upstream full-clear command and adds a CLI-pairing-only variant for tests.
bl_cpp = (ROOT / "firmware" / "src" / "ble_link.cpp").read_text(encoding="utf-8")
bl_h = (ROOT / "firmware" / "src" / "ble_link.h").read_text(encoding="utf-8")
p07 = (ROOT / "scripts" / "p0-7-cli.py").read_text(encoding="utf-8")
cli_only_body = bl_cpp.split("void ble_unpair_cli()")[1].split("void ble_unpair()")[0]
full_body = bl_cpp.split("void ble_unpair()")[1]

ck("ble_unpair_cli() forgets CLI pairings but keeps bonds",
   "cli_session_forget_all();" in cli_only_body and
   "deleteAllBonds" not in cli_only_body)
ck("upstream unpair still calls deleteAllBonds()",
   "NimBLEDevice::deleteAllBonds();" in full_body and
   "ble_unpair_cli();" in full_body)
ck("DSL exposes both unpair-cli and unpair",
   'cmd == "unpair-cli"' in command and 'cmd == "unpair"' in command)
ck("P0-7 uses unpair-cli, never the bond-clearing unpair",
   'board.cmd("unpair-cli")' in p07 and 'board.cmd("unpair")' not in p07)
ck("ble_link.h declares the split API",
   "void ble_unpair_cli();" in bl_h)

failed = [n for n, ok, _ in CHECKS if not ok]
for name, ok, detail in CHECKS:
    if not ok:
        print(f"FAIL: {name}" + (f" -- {detail}" if detail else ""), file=sys.stderr)
print(f"{len(CHECKS) - len(failed)}/{len(CHECKS)} P0-8/P0-9 assertions passed")
sys.exit(1 if failed else 0)
