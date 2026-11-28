#!/usr/bin/env python3
"""P0-7: verify the encrypted ...0010 CLI link end to end on real hardware.

Sequence (see docs/p0-checklist.md, "P0-7 加密 CLI 链路"):
  0. RTS-pulse reset over COM7  -> reopens the 3-minute PAIR window; capture
     the boot log (`cli: 0 paired client(s), board id ..., window 180 s`).
     `unpair-cli` clears only the CLI pairing store (bonds kept) so the run
     is repeatable without dropping Android's HOGP pairing.
  1. scan -> connect -> start_notify(cli_out)
  2. PAIR -> PAIRED, verify the board's PairMAC, keep K in memory only
  3. HELLO -> WELCOME, verify HelloMAC, derive the two AES-128-GCM keys
  4. DATA: send ping/info/pace/diag/result/status, collect sealed 'r' replies
     and 's' status JSON (cli=1, pair countdown)
  5. disconnect BLE, reconnect, HELLO ONLY (no PAIR), send a command again
     -> proves the pairing survives a link drop. Also checks an unknown
     client_id is rejected with 0xE0 "not paired".
  6. serial log evidence: 'cli: paired a new client', two 'cli: session up',
     'ble: central disconnected'.

Never writes K / session keys / private keys to disk. Machine-readable result:
docs/p0-7-cli.json.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import time
import traceback
from pathlib import Path

import serial

ROOT = Path(__file__).resolve().parents[1]
# cli_client lives in the single Python host package (host/), not scripts/.
sys.path.insert(0, str(ROOT / "host"))
from cli_client import (BoardError, Link, ble_connect_kwargs, find_board,
                        hello, pair, vector_test)
VECTORS = ROOT / "docs" / "upstream-cli-vectors.json"
OUT = ROOT / "docs" / "p0-7-cli.json"

CMDS = ["1 ping", "2 info", "3 pace", "4 diag", "5 result 1", "6 status"]
RECONNECT_CMD = "7 ping"


class BoardSerial:
    """Synchronous serial debug channel. drain() is called outside the event
    loop (or via asyncio.to_thread) so it never blocks BLE notification delivery."""

    def __init__(self, port: str, baud: int = 115200):
        self.s = serial.Serial()
        self.s.port = port
        self.s.baudrate = baud
        self.s.timeout = 0.05
        self.s.dtr = False   # MUST precede open(): CP210x auto-download circuit
        self.s.rts = False
        self.s.open()
        self.log: list[str] = []
        self.buf = ""
        self.seq = 1

    def drain(self) -> None:
        while True:
            chunk = self.s.read(8192)
            if not chunk:
                break
            self.buf += chunk.decode("utf-8", "replace")
            while "\n" in self.buf:
                line, self.buf = self.buf.split("\n", 1)
                line = line.rstrip("\r")
                if line.strip():
                    self.log.append(line)

    def reset(self, settle: float = 6.0) -> None:
        self.drain()
        self.s.rts = True       # EN low -> reset
        time.sleep(0.15)
        self.s.rts = False      # EN high -> boot
        t0 = time.monotonic()
        while time.monotonic() - t0 < settle:
            self.drain()
            time.sleep(0.05)

    def cmd(self, body: str, wait: float = 1.5):
        self.drain()
        cid = self.seq
        self.seq += 1
        self.s.write(f"{cid} {body}\n".encode())
        pat = re.compile(rf"^{cid} (ok|err)\b")
        t0 = time.monotonic()
        while time.monotonic() - t0 < wait:
            self.drain()
            for line in reversed(self.log):
                if pat.match(line):
                    return cid, line
            time.sleep(0.03)
        return cid, None

    def mark(self) -> int:
        return len(self.log)

    def since(self, mark: int) -> list[str]:
        return self.log[mark:]

    def close(self) -> None:
        try:
            self.s.close()
        except Exception:
            pass


async def wait_reply(sess, timeout: float, statuses: list | None):
    """Collect 's' status frames while waiting for one 'r' reply."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while True:
        rem = end - loop.time()
        if rem <= 0:
            return None, None, "timeout"
        try:
            ctr, kind, body = await sess.recv_msg(rem)
        except TimeoutError:
            return None, None, "timeout"
        except Exception as e:
            return None, None, f"{type(e).__name__}: {e}"
        if kind == "s" and statuses is not None:
            try:
                statuses.append(json.loads(body.decode("utf-8", "replace")))
            except Exception:
                pass
            continue
        if kind == "r":
            return body.decode("utf-8", "replace"), ctr, None


async def phase1(addr: str, client_id: bytes, rec: dict, board: BoardSerial):
    """PAIR + HELLO + command round trips. Returns (K, board_id) in memory."""
    from bleak import BleakClient

    c = BleakClient(addr, timeout=20.0)
    await c.connect(**ble_connect_kwargs())
    link = Link(c)
    await link.start()
    try:
        k, board_id = await pair(link, client_id, timeout=6.0)
        rec["pair"] = {"ok": True, "board_id": board_id.hex(), "pair_mac_verified": True}
        await asyncio.to_thread(board.drain)

        sess = await hello(link, client_id, k, timeout=6.0)
        rec["hello"] = {"ok": True, "hello_mac_verified": True}

        statuses: list[dict] = []
        replies = []
        for line in CMDS:
            await sess.send(line)
            reply, ctr, err = await wait_reply(sess, 6.0, statuses)
            replies.append({"cmd": line, "reply": reply, "b_ctr": ctr, "error": err})
        # Collect a few 1 Hz heartbeats: proves the encrypted 's' stream and
        # gives >=2 samples of the pairing-window countdown.
        await wait_reply(sess, 3.0, statuses)  # only 's' frames, no 'r' expected
        rec["commands"] = replies
        rec["statuses"] = statuses
        return k, board_id
    finally:
        await c.disconnect()


def phase2_worker(payload: dict) -> dict:
    """Reconnect verification, designed to run in a FRESH Python process.

    WinRT's BLE stack caches a device object per process; reconnecting to a
    device it just dropped in the same process makes GetGattServicesAsync /
    start_notify abort with ERROR_OPERATION_ABORTED. A new process re-initialises
    the stack and makes the reconnect deterministic. K and client_id arrive via
    stdin only - they are never written to disk or the command line.
    """
    from bleak import BleakClient

    async def go():
        cid = bytes.fromhex(payload["client_id"])
        k = bytes.fromhex(payload["k"])
        r: dict = {}
        found = await find_board(payload.get("scan_timeout", 8.0))
        r["address"] = found
        c = BleakClient(found, timeout=25.0)
        connected = False
        try:
            await c.connect(**ble_connect_kwargs())
            connected = True
            link = Link(c)
            await link.start()

            # An unpaired client_id must be rejected by the board (0xE0).
            try:
                await hello(link, b"\xEE" * 16, k, timeout=4.0)
                r["unknown_client"] = "NO_ERROR (should have been rejected)"
            except BoardError as e:
                r["unknown_client"] = str(e)
            except Exception as e:
                r["unknown_client"] = f"{type(e).__name__}: {e}"

            # The saved pairing is reused: HELLO only, NO PAIR frame.
            sess = await hello(link, cid, k, timeout=6.0)
            r["hello_only_ok"] = True
            r["pair_called"] = False
            await sess.send(RECONNECT_CMD)
            reply, ctr, err = await wait_reply(sess, 6.0, None)
            r["cmd"] = RECONNECT_CMD
            r["reply"] = reply
            r["b_ctr"] = ctr
            r["error"] = err
        finally:
            if connected:
                try:
                    await c.disconnect()
                except Exception:
                    pass
        return r

    return asyncio.run(go())


def run_phase2_subprocess(payload: dict) -> dict:
    """Blocking helper, called via asyncio.to_thread from the main run."""
    p = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--phase2"],
        input=json.dumps(payload).encode("utf-8"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=150,
    )
    out = p.stdout.decode("utf-8", "replace")
    err = p.stderr.decode("utf-8", "replace")
    lines = [l for l in out.splitlines() if l.startswith("P0-7-PHASE2:")]
    if not lines:
        return {"error": "no phase2 result", "rc": p.returncode,
                "stdout_tail": out[-600:], "stderr_tail": err[-800:]}
    return json.loads(lines[-1][len("P0-7-PHASE2:"):])


def verdict(rec: dict) -> tuple[str, str]:
    checks = []

    def add(name, ok):
        checks.append((name, bool(ok)))

    add("upstream vectors 20/20", rec.get("vectors", {}).get("passed") is True)
    add("PAIR/PAIRED + PairMAC", rec.get("pair", {}).get("ok"))
    add("HELLO/WELCOME + HelloMAC", rec.get("hello", {}).get("ok"))
    cmds = rec.get("commands", [])
    add("all 6 encrypted command replies", len(cmds) == 6 and all(
        c["reply"] and c["reply"].startswith(c["cmd"].split()[0] + " ok") for c in cmds))
    sts = rec.get("statuses", [])
    add("status reports cli=1", any(s.get("cli") == 1 for s in sts))
    pairs = [s.get("pair") for s in sts if isinstance(s.get("pair"), int)]
    add("pair window counts down", len(pairs) >= 2 and pairs[-1] < pairs[0])
    rc = rec.get("reconnect", {})
    add("unknown client rejected", rc.get("unknown_client") == "not paired")
    add("reconnect HELLO-only works", rc.get("hello_only_ok") and rc.get("reply", "").startswith("7 ok"))
    ev = rec.get("evidence", {})
    add("serial: paired a new client", ev.get("paired_line") is not None)
    add("serial: two session up", ev.get("session_up_count", 0) >= 2)
    add("serial: central disconnected", ev.get("disconnect_count", 0) >= 1)
    add("board id matches boot log", ev.get("board_id_match") is True)

    rec["checks"] = [{"name": n, "ok": ok} for n, ok in checks]
    bad = [n for n, ok in checks if not ok]
    if not bad:
        return "PASS", "all " + str(len(checks)) + " checks passed"
    return "FAIL", "failed: " + ", ".join(bad)


async def run(args):
    rec: dict = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "port": args.port}
    client_id = os.urandom(16)
    rec["client_id_prefix"] = client_id[:4].hex()   # never persist the full id or K

    # 0. protocol self-test against upstream golden vectors
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        vrc = vector_test(str(VECTORS))
    out = buf.getvalue().strip().splitlines()
    m = re.search(r"(\d+)/(\d+) vector assertions passed", buf.getvalue())
    rec["vectors"] = {"rc": vrc, "passed": vrc == 0 and bool(m) and m.group(1) == m.group(2),
                      "summary": out[-1] if out else "", "assertions": int(m.group(2)) if m else 0}

    board = BoardSerial(args.port)
    try:
        mark = board.mark()
        board.reset(settle=6.0)
        boot = board.since(mark)
        rec["boot_log"] = boot
        bm = re.search(r"cli: (\d+) paired client\(s\), board id ([0-9A-F]{12}), window (\d+) s",
                       "\n".join(boot))
        rec["boot"] = {"paired_clients": int(bm.group(1)), "board_id": bm.group(2),
                       "window_s": int(bm.group(3))} if bm else {}
        # cmd() prepends the id itself; pass the bare command, never "<id> cmd".
        # unpair-cli keeps Android's HOGP bond: the phone auto-reconnects after
        # the RTS reset instead of needing a manual re-pair (see docs/protocol.md).
        cid, unpair_reply = board.cmd("unpair-cli")
        rec["unpair_cli_reply"] = unpair_reply

        addr = await find_board(args.scan_timeout)
        rec["address"] = addr
        mark1 = board.mark()
        k, board_id = await phase1(addr, client_id, rec, board)
        await asyncio.to_thread(board.drain)

        board.mark()
        await asyncio.sleep(1.5)
        # K / client_id travel over stdin to a fresh process; never persisted.
        rec["reconnect"] = await asyncio.to_thread(run_phase2_subprocess, {
            "addr": addr,
            "client_id": client_id.hex(),
            "k": k.hex(),
            "scan_timeout": args.scan_timeout,
        })
        rec["reconnect_address"] = rec["reconnect"].get("address")
        await asyncio.to_thread(board.drain)

        all_lines = board.since(mark1)
        ev = rec["evidence"] = {}
        ev["paired_line"] = next((l for l in all_lines if "paired a new client" in l), None)
        ev["session_up_count"] = sum(1 for l in all_lines if "cli: session up" in l)
        ev["disconnect_count"] = sum(1 for l in all_lines if "ble: central disconnected" in l)
        ev["connect_count"] = sum(1 for l in all_lines if "ble: central connected" in l)
        ev["board_id_match"] = (rec.get("pair", {}).get("board_id", "").upper()
                                == rec.get("boot", {}).get("board_id", "NOPE"))
        rec["serial_lines"] = all_lines

        v, why = verdict(rec)
        rec["verdict"], rec["why"] = v, why
    except Exception as e:
        rec["verdict"] = "ERROR"
        rec["why"] = f"{type(e).__name__}: {e}"
        import traceback
        rec["traceback"] = traceback.format_exc()
    finally:
        board.close()

    OUT.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n=== P0-7 {rec['verdict']}: {rec['why']} ===")
    for c in rec.get("checks", []):
        print(("  PASS  " if c["ok"] else "  FAIL  ") + c["name"])
    print(f"\nresult -> {OUT}")
    return 0 if rec["verdict"] == "PASS" else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", default="COM7", help="serial debug port (default COM7)")
    ap.add_argument("--scan-timeout", type=float, default=8.0)
    ap.add_argument("--phase2", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.phase2:
        payload = json.load(sys.stdin)
        try:
            res = phase2_worker(payload)
        except Exception as e:
            res = {"error": f"{type(e).__name__}: {e}", "traceback": traceback.format_exc()}
        print("P0-7-PHASE2:" + json.dumps(res, ensure_ascii=False))
        sys.exit(0)
    sys.exit(asyncio.run(run(a)))
