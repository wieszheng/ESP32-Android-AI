#!/usr/bin/env python3
"""E9: standalone Windows-HOGP-takeover diagnosis (read-only).

Two modes:

  * ``--offline``  -- pure-function demo of host/hogp_guard.diagnose() over
    four synthetic GATT discovery results. No BLE, no board, no phone.
  * real device   -- scan for the board, connect with the production
    ``BluetoothCacheMode.UNCACHED`` policy, list the discovered services /
    characteristics and classify them. Prints the Chinese remedy when Windows
    has cached only the standard HID services.

This script is strictly read-only: it never pairs, never writes a
characteristic, never kills anything, and never injects input. Use it when a
connection times out with an opaque ``...0012 not found`` error.

    python scripts/e9-hogp-check.py --offline
    python scripts/e9-hogp-check.py --transport ble
    python scripts/e9-hogp-check.py --transport plain --address 8C:94:DF:46:00:1A
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from host import cli_client as cc       # noqa: E402
from host import config as C            # noqa: E402
from host import hogp_guard as HG       # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def ck(name: str, cond, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))
    print(("  PASS  " if cond else "  FAIL  ") + name +
          (f"  [{detail}]" if detail and not cond else ""), flush=True)


def offline() -> int:
    base = C.BASE_UUID
    healthy = [base + "0010", base + "0011", base + "0012", base + "0013",
               base + "0000", base + "0001", base + "0002", base + "0003"]
    takeover = ["00001812-0000-1000-8000-00805f9b34fb",
                "0000180a-0000-1000-8000-00805f9b34fb",
                "0000180f-0000-1000-8000-00805f9b34fb"]
    partial = [base + "0010", base + "0011"]
    empty: list[str] = []

    ok = HG.diagnose(healthy, "ble")
    ck("healthy GATT: no takeover", ok["takeover"] is False and
       ok["incomplete"] is False, json.dumps(ok, ensure_ascii=False))
    ck("healthy GATT: agent service seen", ok["agentService"] is True)

    bad = HG.diagnose(takeover, "ble")
    ck("cached standard HID: takeover detected", bad["takeover"] is True)
    ck("cached standard HID: agent service absent",
       bad["agentService"] is False and bad["missingService"] == base + "0010")
    ck("cached standard HID: abort advised", HG.should_abort(bad) is True)
    ck("cached standard HID: Chinese remedy present",
       any("忘记" in x for x in bad["advice"]) and
       any("dongle" in x for x in bad["advice"]))

    part = HG.diagnose(partial, "ble")
    ck("partial discovery: incomplete flagged", part["incomplete"] is True)
    ck("partial discovery: missing chars listed",
       base + "0012" in part["missing"] and base + "0013" in part["missing"])

    none = HG.diagnose(empty, "ble")
    ck("empty discovery is NOT mislabelled as takeover",
       none["empty"] is True and none["takeover"] is False and
       HG.should_abort(none) is False)

    plain_ok = HG.diagnose(healthy, "plain")
    ck("plain transport checks ...0000/0001/0002/0003",
       plain_ok["agentService"] is True and plain_ok["incomplete"] is False)
    ck("error decoration keeps the original exception",
       "TimeoutError" in HG.decorate_connect_error(TimeoutError("boom")))

    bad_n = [c for c in CHECKS if not c[1]]
    print(f"\n{len(CHECKS) - len(bad_n)}/{len(CHECKS)} E9 offline diagnostics passed")
    return 1 if bad_n else 0


async def real(transport: str, address: str) -> int:
    from bleak import BleakClient

    print(f"=== E9 HOGP check transport={transport} ===", flush=True)
    try:
        addr = address or await cc.find_board(C.SCAN_TIMEOUT_S)
    except Exception as e:
        print(HG.decorate_scan_error(e))
        return 1
    print(f"board address: {addr}")
    client = BleakClient(addr, timeout=C.BLE_TIMEOUT_S)
    try:
        await client.connect(**cc.ble_connect_kwargs())
    except Exception as e:
        print(HG.decorate_connect_error(e))
        return 1

    uuids: list[str] = []
    lines: list[str] = []
    try:
        for svc in client.services:
            uuids.append(str(svc.uuid))
            lines.append(f"  service {svc.uuid}")
            for ch in getattr(svc, "characteristics", ()) or ():
                uuids.append(str(ch.uuid))
                lines.append(f"      char {ch.uuid}")
    except Exception as e:
        print(f"service enumeration failed: {type(e).__name__}: {e}")

    print("\n".join(lines) if lines else "(no services discovered)")
    diag = HG.diagnose(uuids, transport)
    print(json.dumps(diag, ensure_ascii=False, indent=2))
    if diag["takeover"]:
        print("\n" + HG.format_advice(diag))
    if diag["incomplete"] and not diag["takeover"]:
        print("\n[warning] " + HG.format_advice(diag))
    if not diag["empty"] and not diag["incomplete"]:
        print(f"OK: {transport} GATT database is complete "
              f"({len(uuids)} services/characteristics).")

    try:
        await client.disconnect()
    except Exception:
        pass
    return 1 if diag["takeover"] or diag["incomplete"] else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--offline", action="store_true",
                    help="pure-function self-test, no hardware")
    ap.add_argument("--transport", default="ble", choices=["ble", "plain"])
    ap.add_argument("--address", default="", help="skip scanning, use this address")
    a = ap.parse_args()
    if a.offline:
        return offline()
    return asyncio.run(real(a.transport, a.address))


if __name__ == "__main__":
    sys.exit(main())
