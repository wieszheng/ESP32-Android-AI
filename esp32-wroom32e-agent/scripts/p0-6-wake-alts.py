#!/usr/bin/env python3
"""P0-6 / wake alternatives: find an HID action that ACTUALLY wakes the screen.

`wake` (zero-delta mouse report) was proven ineffective on ColorOS 16: the
board sent the report (diag sent +1, failed 0), but getevent saw no EV_REL at
all and mWakefulness stayed Dozing. This script re-runs the screen-off test
for a list of candidate commands and ranks them by "wakes + side effects".

The winning candidate (`move 1 0`) was adopted: firmware `wake` now sends +1
then -1 on X (net zero). Re-test PASS: docs/p0-6-wake.json.

Run:
    python scripts/p0-6-wake-alts.py
    python scripts/p0-6-wake-alts.py --cases "move 1 0,click,key space"

It reuses helpers from p0-6-wake.py (same adb / serial / getevent plumbing).
"""
import argparse
import importlib.util
import json
import os
import re
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RESULT_JSON = os.path.join(ROOT, "docs", "p0-6-wake-alts.json")

_spec = importlib.util.spec_from_file_location(
    "wake_mod", os.path.join(HERE, "p0-6-wake.py")
)
w = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(w)


# Candidates ordered by how clean the wake would be (no navigation, no click).
CASES = [
    ("move 1 0",   "non-zero REL_X +1 (2 px); pair with -1 => net zero"),
    ("scroll 1 0", "REL_WHEEL +1, relative event, no pointer/navigation"),
    ("click",      "BTN_LEFT down/up (EV_KEY)"),
    ("key space",  "Keyboard KEY_SPACE (EV_KEY)"),
    ("key esc",    "Keyboard KEY_ESC (EV_KEY)"),
    ("back",       "Consumer AC_BACK (EV_KEY KEY_BACK)"),
    ("homescreen", "Consumer AC_HOME (EV_KEY KEY_HOMEPAGE)"),
    ("volup",      "Consumer VOL_UP - expected NEGATIVE control"),
]


def state():
    return w.state()


def awake(s):
    return w.awake(s)


def ensure_awake():
    for _ in range(3):
        if awake(state()):
            return True
        w.press_power()
        time.sleep(0.8)
    return awake(state())


def ensure_asleep():
    for _ in range(3):
        if not awake(state()):
            return True
        w.press_power()
        time.sleep(0.8)
    return not awake(state())


def volume():
    out = w.sh("dumpsys audio")
    m = re.search(r"- STREAM_MUSIC:.*?streamVolume:(\d+)", out, re.S)
    return int(m.group(1)) if m else None


def observe(seconds=4.0):
    timeline = []
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        s = state()
        timeline.append(s)
        if awake(s):
            return s, timeline
        time.sleep(0.25)
    return state(), timeline


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", help="comma-separated command subset")
    ap.add_argument("--observe", type=float, default=4.0)
    args = ap.parse_args()

    wanted = set(args.cases.split(",")) if args.cases else None
    cases = [(b, n) for b, n in CASES if not wanted or b in wanted]

    print("=== 设备 ===")
    print("  " + w.adb("devices").strip().replace("\n", " | "))
    vol0 = volume()
    print(f"  初始 STREAM_MUSIC streamVolume={vol0}")

    board = w.Board(w.PORT)
    results = []

    for body, note in cases:
        print(f"\n--- 候选: {body}  ({note}) ---")
        if not ensure_awake():
            print("  !! 无法回到 Awake，跳过")
            continue
        board.cmd("reset")
        d0 = board.diag()

        if not ensure_asleep():
            print("  !! 无法熄屏，跳过")
            continue
        s_sleep = state()          # baseline AFTER screen-off (lastWakeMs)
        base_wake = s_sleep["lastWakeMs"]

        # short control: no HID command at all
        idle = []
        end = time.monotonic() + 1.2
        while time.monotonic() < end:
            s = state()
            idle.append(s)
            if awake(s):
                break
            time.sleep(0.3)
        control_clean = not any(awake(s) for s in idle)

        ev = w.EvtListener()
        time.sleep(0.4)
        s_before = state()
        control_clean = control_clean and not awake(s_before)

        cid, reply = board.cmd(body, wait=2.0)
        final, timeline = observe(args.observe)
        lines = ev.drain()
        esp_lines = [
            l for l in lines
            if re.search(r"event(13|14):.*EV_(REL|KEY|SYN)", l)
        ]
        d1 = board.diag()

        woke = awake(final)
        stamp = final["lastWakeMs"] > base_wake
        ok = control_clean and woke and stamp
        verdict = ("PASS" if ok else
                   "FAIL" if control_clean and not woke else
                   "INCONCLUSIVE")
        rec = {
            "command": body, "note": note, "id": cid, "reply": reply,
            "screen_off": s_sleep, "control_clean": control_clean,
            "state_before_cmd": s_before, "state_final": final,
            "lastWakeMs_before": base_wake, "lastWakeMs_after": final["lastWakeMs"],
            "woke": woke, "stamp_changed": stamp, "verdict": verdict,
            "latency_ms": round((timeline[-1]["ts"] - s_before["ts"]) * 1000),
            "ev_lines": esp_lines[:20], "ev_count": len(esp_lines),
            "diag_before": d0, "diag_after": d1,
        }
        results.append(rec)
        print(f"  reply={reply}  woke={woke} stamp={stamp} "
              f"({base_wake}->{final['lastWakeMs']}) "
              f"ev={len(esp_lines)}行  verdict={verdict}")
        for l in esp_lines[:6]:
            print(f"    {l.strip()}")

        # restore side effects / prepare for next case
        if body == "volup" and volume() != vol0:
            board.cmd("voldn")
        ensure_awake()

    board.close()

    # final volume correction
    vol1 = volume()
    if vol0 is not None and vol1 is not None and vol1 != vol0:
        print(f"\n  音量校正: {vol0} -> {vol1}")
        b = w.Board(w.PORT)
        for _ in range(abs(vol1 - vol0) // 10):
            b.cmd("volup" if vol1 < vol0 else "voldn")
        b.close()
        print(f"  校正后: {volume()}")
    else:
        print(f"\n  音量未变: {vol0} -> {vol1}")

    with open(RESULT_JSON, "w", encoding="utf-8") as f:
        json.dump({"initial_volume": vol0, "final_volume": volume(),
                   "cases": results}, f, ensure_ascii=False, indent=2)

    print("\n=== 汇总（按可用性排序）===")
    for r in sorted(results, key=lambda x: (x["verdict"] != "PASS", x["command"])):
        print(f"  {r['command']:12s} {r['verdict']:12s} "
              f"woke={str(r['woke']):5s} ev={r['ev_count']:3d}  {r['note']}")
    print(f"=== 结果 JSON: {RESULT_JSON} ===")


if __name__ == "__main__":
    main()
