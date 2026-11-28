#!/usr/bin/env python3
"""Minimal BLE client for the plain ...0000 service of firmware/ (ESP32-WROOM-32E).

Usage:
  pip install bleak
  python scripts/ble-probe.py --scan
  python scripts/ble-probe.py --cmd "1 ping" --cmd "2 home" --cmd "3 move 100 0"
  python scripts/ble-probe.py --interactive
  python scripts/ble-probe.py --cmd "9 diag" --status-seconds 3

The encrypted ...0010 service (upstream esp32agent CLI) is intentionally not
implemented here: use the real `esp32agent` CLI for that path.
"""
import argparse
import asyncio
import platform
import sys

try:
    from bleak import BleakClient, BleakScanner
except ImportError:
    sys.exit("bleak is required: pip install bleak")

BASE = "6e400001-a9e8-4b1b-9c39-6d6f8a3c"
CMD = BASE + "0001"
REPLY = BASE + "0002"
STATUS = BASE + "0003"


async def find(name_filter: str):
    print("scanning for 5 s ...", flush=True)
    devices = await BleakScanner.discover(timeout=5.0)
    hits = []
    for d in devices:
        nm = d.name or ""
        rssi = getattr(d, "rssi", None)
        if rssi is None and getattr(d, "metadata", None):
            rssi = d.metadata.get("rssi")
        if "ESP32 Agent" in nm:
            print(f"  {d.address}  {nm}  rssi={rssi}")
            hits.append(d.address)
    if name_filter:
        hits = [a for a in hits if name_filter.upper().replace(":", "") in a.upper().replace(":", "")]
    if not hits:
        sys.exit("no ESP32 Agent found (check serial log: 'ble: advertising as ...')")
    return hits[0]


WINDOWS_HID_HINT = """\
The ...0000 command service was not visible in GATT discovery.

The firmware side is almost certainly fine: check the serial log for
  'ble: svc start plain=1 cli=1'  (both services registered successfully).
On Windows the Bluetooth stack claims HOGP devices as a system HID mouse and
only exposes GAP / GATT / Device Information / Battery to GATT clients, so the
vendor services stay hidden. This does NOT affect Android.

Workarounds for desktop probing:
  * pair 'ESP32 Agent XXXX' in Windows Settings > Bluetooth, then retry;
  * or verify + exercise the service from Android with nRF Connect;
  * or remove/forget the device in Windows Bluetooth settings and retry
    with --address while the board is freshly reset.
"""


async def run(args):
    address = args.address or await find(args.name)

    # WinRT caches the GATT database; force a fresh discovery.
    kw = {"winrt": {"use_cached": False}} if platform.system() == "Windows" else {}
    async with BleakClient(address, timeout=15.0, **kw) as client:
        print(f"connected to {address}", flush=True)

        seen = {ch.uuid.lower() for s in client.services for ch in s.characteristics}
        missing = [u for u in (CMD, REPLY, STATUS) if u.lower() not in seen]
        if missing:
            print(f"services discovered: {len(list(client.services))}; missing {len(missing)} characteristic(s)",
                  flush=True)
            print(WINDOWS_HID_HINT, file=sys.stderr)
            return 1

        def on_reply(_char, data: bytearray):
            print(f"  <- reply : {bytes(data).decode('utf-8', 'replace')}", flush=True)

        def on_status(_char, data: bytearray):
            print(f"  <- status: {bytes(data).decode('utf-8', 'replace')}", flush=True)

        await client.start_notify(REPLY, on_reply)
        await client.start_notify(STATUS, on_status)

        async def send(line: str):
            line = line.strip()
            if not line:
                return
            print(f"  -> cmd   : {line}", flush=True)
            await client.write_gatt_char(CMD, line.encode("utf-8"))
            await asyncio.sleep(0.25)

        for line in args.cmd:
            await send(line)

        if args.interactive:
            print("interactive mode; type a command line (e.g. '5 click'), Ctrl-D to quit")
            loop = asyncio.get_event_loop()
            while True:
                try:
                    line = await loop.run_in_executor(None, sys.stdin.readline)
                except (EOFError, KeyboardInterrupt):
                    break
                if not line:
                    break
                await send(line)

        if args.status_seconds > 0:
            await asyncio.sleep(args.status_seconds)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--address", help="BLE address (skips scanning)")
    p.add_argument("--name", default="", help="filter discovered devices by address substring")
    p.add_argument("--cmd", action="append", default=[], help="a '<id> <command>' line, repeatable")
    p.add_argument("--interactive", action="store_true", help="read command lines from stdin")
    p.add_argument("--status-seconds", type=float, default=0, help="stay connected N seconds to receive status")
    p.add_argument("--scan", action="store_true", help="only scan and exit")
    args = p.parse_args()

    if args.scan:
        asyncio.run(find(""))
        return
    if not args.cmd and not args.interactive and args.status_seconds == 0:
        p.print_help()
        return
    rc = asyncio.run(run(args))
    if rc:
        sys.exit(rc)


if __name__ == "__main__":
    main()
