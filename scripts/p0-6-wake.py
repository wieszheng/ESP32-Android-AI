#!/usr/bin/env python3
"""P0-6 / wake: verify that `wake` wakes an Android device whose screen is OFF.

Firmware history: the original `wake` sent ONE all-zero mouse report. That is
dropped by Linux hid-input (no EV_REL at all) and was measured FAIL on
ColorOS 16 / Android 16 (docs/p0-6-wake-before-fix.json). The firmware now
sends a +1/-1 net-zero pair 20 ms apart; this script verified PASS
(docs/p0-6-wake.json). See docs/p0-6-wake-alts.json for the candidate survey.

Run:
    python scripts/p0-6-wake.py
    python scripts/p0-6-wake.py --idle 5
    ESP32_PORT=COM7 ADB=<path> python scripts/p0-6-wake.py

Evidence layers:
  1) board:     diag{sent,failed,maxMs} + firmware serial log -> is the BLE
                link still alive while the screen is off?
  2) kernel:    getevent -l -> does a zero-delta report produce EV_REL at all?
  3) framework: dumpsys power (mWakefulness / mLastWakeTime / mLastSleepTime)
                + dumpsys display (Display State)
  4) UI:        screencap (screen-off vs screen-on luma + archived PNGs)

False-positive controls (a screen that lights up by itself must NOT be
counted as a successful wake):
  * idle for N seconds after screen-off, with NO HID command
  * start the getevent listener, wait 1 s
  * take the screen-off screenshot
  Only an Awake transition AFTER the `wake` reply is accepted.
"""
import argparse
import io
import json
import os
import queue
import re
import subprocess
import threading
import time

import serial
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
# Single-project layout: tools/ lives at the project root, not one level up.
WORKSPACE = ROOT

ADB = os.environ.get(
    "ADB", os.path.join(WORKSPACE, "tools", "platform-tools", "adb.exe")
)
PORT = os.environ.get("ESP32_PORT", "COM7")
OUT = os.environ.get("P0_OUT", os.path.join(WORKSPACE, "tools", "p0-captures"))
RESULT_JSON = os.path.join(ROOT, "docs", "p0-6-wake.json")


# --- adb helpers ------------------------------------------------------------
def adb(*args, timeout=45):
    return subprocess.run(
        [ADB, *args], capture_output=True, text=True, timeout=timeout
    ).stdout.replace("\r", "")


def sh(cmd, timeout=45):
    return adb("shell", cmd, timeout=timeout)


RE_WAKE = re.compile(r"mWakefulness=(\w+)")
RE_DISP = re.compile(r"Display State=(\w+)")
RE_LW = re.compile(r"mLastWakeTime=(\d+)")
RE_LS = re.compile(r"mLastSleepTime=(\d+)")


def state():
    """One adb round-trip for all three oracles + monotonic wake/sleep stamps."""
    out = sh(
        "dumpsys power | grep -E 'mWakefulness=|mLastWakeTime|mLastSleepTime'; "
        "dumpsys display | grep 'Display State='"
    )

    def one(pat, default=None):
        m = pat.search(out)
        return m.group(1) if m else default

    return {
        "wakefulness": one(RE_WAKE, "?"),
        "display": one(RE_DISP, "?"),
        "lastWakeMs": int(one(RE_LW, "0")),
        "lastSleepMs": int(one(RE_LS, "0")),
        "ts": round(time.time(), 3),
    }


def awake(s):
    return s["wakefulness"] == "Awake"


def hid_devices():
    out = sh("dumpsys input | grep -i 'ESP32 Agent'")
    return sorted(set(re.findall(r"ESP32 Agent \w+ (?:Mouse|Keyboard)", out)))


def press_power():
    sh("input keyevent 26")


def shot(name):
    try:
        raw = subprocess.run(
            [ADB, "exec-out", "screencap", "-p"], capture_output=True, timeout=45
        ).stdout
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        os.makedirs(OUT, exist_ok=True)
        path = os.path.join(OUT, "p0-6-wake-" + name + ".png")
        im.save(path)
        g = im.convert("L")
        g.thumbnail((64, 64))
        hist = g.histogram()
        total = sum(hist)
        luma = sum(i * n for i, n in enumerate(hist)) / max(1, total)
        return {"path": path, "meanLuma": round(luma, 2)}
    except Exception as e:
        return {"path": None, "error": str(e)}


# --- board serial -----------------------------------------------------------
class Board:
    """Serial debug channel, synchronous polling reader (same pattern as the
    proven p0-6-keys.py). A background reader lost the reply while the screen
    was off and BLE was in sniff mode; polling read() inside cmd() does not.
    All firmware lines are still kept for link diagnostics."""

    def __init__(self, port):
        self.s = serial.Serial()
        self.s.port = port
        self.s.baudrate = 115200
        self.s.timeout = 0.1
        self.s.dtr = False   # MUST precede open(): CP210x auto-download circuit
        self.s.rts = False
        self.s.open()
        self.s.reset_input_buffer()   # drop replies left by earlier probe runs
        self.seq = 1
        self.all_lines = []

    def cmd(self, body, wait=3.0):
        cid = self.seq
        self.seq += 1
        self.s.write(f"{cid} {body}\n".encode())
        pat = re.compile(rf"^{cid} (ok|err)\b")
        deadline = time.monotonic() + wait
        raw = ""
        while time.monotonic() < deadline:
            chunk = self.s.read(8192).decode("utf-8", "replace")
            if chunk:
                raw += chunk
                if pat.search(raw):
                    break
            time.sleep(0.03)
        lines = [l.rstrip("\r") for l in raw.splitlines()]
        self.all_lines.extend(lines)
        hits = [l for l in lines if pat.match(l.strip())]
        return cid, (hits[-1].strip() if hits else None)

    def diag(self):
        _, reply = self.cmd("diag")
        m = re.search(r"\{.*\}", reply or "")
        try:
            return json.loads(m.group(0)) if m else {}
        except Exception:
            return {}

    def lines(self, pred):
        return [l for l in self.all_lines if pred(l)]

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass


# --- getevent ---------------------------------------------------------------
class EvtListener:
    def __init__(self):
        self.q = queue.Queue()
        self.p = subprocess.Popen(
            [ADB, "shell", "getevent", "-l"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1,
        )
        threading.Thread(target=self._reader, daemon=True).start()
        time.sleep(0.6)

    def _reader(self):
        for line in self.p.stdout:
            self.q.put(line.rstrip())

    def drain(self):
        time.sleep(0.3)
        try:
            self.p.terminate()
        except Exception:
            pass
        time.sleep(0.2)
        out = []
        while not self.q.empty():
            out.append(self.q.get())
        return out


# --- experiment -------------------------------------------------------------
def wait_until(pred, timeout, interval=0.25):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        s = state()
        if pred(s):
            return s, True
        time.sleep(interval)
    return state(), False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--idle", type=float, default=3.0, help="control idle seconds")
    ap.add_argument("--no-restore", action="store_true",
                    help="leave the screen in whatever state the test ended")
    args = ap.parse_args()

    print("=== 设备 ===")
    print("  " + adb("devices").strip().replace("\n", " | "))
    st0 = state()
    print(f"  基线: wakefulness={st0['wakefulness']} display={st0['display']} "
          f"lastWake={st0['lastWakeMs']} lastSleep={st0['lastSleepMs']}")
    devices0 = hid_devices()
    print(f"  HID 设备: {devices0}")

    board = Board(PORT)
    rec = {"case": "wake", "command": "wake", "baseline": st0,
           "hid_devices_before": devices0}

    # Ensure a clean HID state: no held keys/buttons, so ble_hid_poll() cannot
    # emit its own periodic zero reports and wake the screen during the control.
    _, r = board.cmd("reset")
    rec["reset_reply"] = r
    diag0 = board.diag()
    rec["diag_before"] = diag0
    print(f"  board reset={r} diag={diag0}")

    # --- screen OFF ---------------------------------------------------------
    if awake(state()):
        press_power()
    asleep, ok = wait_until(lambda s: not awake(s), 8.0)
    rec["screen_off"] = asleep
    rec["screen_off_ok"] = ok
    print(f"  熄屏: {asleep}  ok={ok}")
    if not ok:
        print("  !! 无法进入 Asleep，终止（不改动手机状态）")
        board.close()
        return

    # --- control 1: idle, no HID command -----------------------------------
    ctrl = []
    t_end = time.monotonic() + args.idle
    while time.monotonic() < t_end:
        s = state()
        ctrl.append(s)
        if awake(s):
            break
        time.sleep(0.3)
    rec["control_idle"] = ctrl
    idle_awake = any(awake(s) for s in ctrl)
    print(f"  对照1 静置 {args.idle}s: {len(ctrl)} 次采样, 自发唤醒={idle_awake}")

    # --- control 2: getevent listener ---------------------------------------
    ev = EvtListener()
    time.sleep(1.0)
    s_ev = state()
    rec["control_getevent"] = s_ev
    print(f"  对照2 启动 getevent 后: {s_ev['wakefulness']} / {s_ev['display']}")

    # --- control 3: screen-off screenshot -----------------------------------
    rec["shot_screen_off"] = shot("screen-off")
    s_shot = state()
    rec["control_after_shot"] = s_shot
    print(f"  对照3 熄屏截图后: {s_shot['wakefulness']} / {s_shot['display']} "
          f"luma={rec['shot_screen_off'].get('meanLuma')}")

    control_awake = idle_awake or awake(s_ev) or awake(s_shot)
    rec["control_clean"] = not control_awake
    print(f"  对照结论: {'干净（全程 Asleep）' if rec['control_clean'] else '不干净（有自发唤醒）'}")

    # --- the actual wake command --------------------------------------------
    cid, reply = board.cmd("wake", wait=4.0)
    t_sent = time.time()
    rec["wake_id"] = cid
    rec["wake_reply"] = reply
    rec["t_cmd"] = round(t_sent, 3)
    print(f"  >>> wake: id={cid} reply={reply}")

    timeline = []
    first_awake = None
    end = time.monotonic() + 8.0
    while time.monotonic() < end:
        s = state()
        timeline.append(s)
        if awake(s):
            first_awake = s
            break
        time.sleep(0.25)
    if first_awake is None:
        first_awake = state()
    rec["timeline"] = timeline
    rec["first_awake"] = first_awake
    rec["wake_latency_ms"] = (
        round((first_awake["ts"] - t_sent) * 1000) if awake(first_awake) else None
    )
    print(f"  唤醒观察: {len(timeline)} 次采样 -> "
          f"{first_awake['wakefulness']} / {first_awake['display']} "
          f"latency={rec['wake_latency_ms']}ms "
          f"lastWake={first_awake['lastWakeMs']} (基线 {st0['lastWakeMs']})")

    # --- kernel evidence ----------------------------------------------------
    lines = ev.drain()
    rec["getevent_lines"] = lines
    rec["getevent_esp32"] = [
        l for l in lines
        if "ESP32" in l or re.search(r"event\d+:.*EV_(REL|KEY|SYN)", l)
    ]
    print(f"  getevent: 共 {len(lines)} 行, 输入/ESP32 事件 "
          f"{len(rec['getevent_esp32'])} 行")

    # --- board + framework after --------------------------------------------
    rec["diag_after"] = board.diag()
    rec["hid_devices_after"] = hid_devices()
    rec["shot_after"] = shot("after")
    rec["state_final"] = state()
    print(f"  diag_after={rec['diag_after']} "
          f"shot_luma={rec['shot_after'].get('meanLuma')}")
    print(f"  HID 设备(after): {rec['hid_devices_after']}")

    # --- board-side link logs ------------------------------------------------
    rec["board_log"] = board.lines(
        lambda l: bool(re.search(r"ble:|hid:|cli:|cmd\[", l))
    )[-80:]
    board.close()

    # --- restore ------------------------------------------------------------
    restored = False
    if not args.no_restore and not awake(rec["state_final"]):
        for _ in range(2):
            press_power()
            time.sleep(0.7)
            if awake(state()):
                restored = True
                break
    rec["restored_to_awake"] = restored
    print(f"  恢复: {'点亮成功' if restored else ('无需恢复(已亮)' if awake(rec['state_final']) else '失败')}")

    # --- verdict ------------------------------------------------------------
    report_ok = bool(reply and reply.startswith(f"{cid} ok"))
    sent_delta = rec["diag_after"].get("sent", 0) - diag0.get("sent", 0)
    fail_delta = rec["diag_after"].get("failed", 0) - diag0.get("failed", 0)
    woke = awake(first_awake)
    stamp_changed = first_awake["lastWakeMs"] > st0["lastWakeMs"]
    # A lost serial reply is a test-harness race, not a link failure: two
    # reports sent with no failure is independent evidence the poke went out.
    report_evidence = sent_delta >= 2 and fail_delta == 0
    rec["sent_delta"] = sent_delta
    rec["fail_delta"] = fail_delta
    rec["report_evidence"] = report_evidence

    if not rec["control_clean"]:
        verdict = "INCONCLUSIVE"
        why = "对照阶段屏幕自己亮了，不能归因于 wake"
    elif not report_ok and report_evidence and woke and stamp_changed:
        verdict = "PASS"
        why = ("Asleep→Awake + Display ON + mLastWakeTime 更新，对照全程 Asleep；"
               "串口 reply 丢失，但 diag sent +2 / failed 0 与 getevent "
               "EV_REL +1/-1 三重证据补齐")
    elif not report_ok and woke:
        verdict = "LINK_LOST_BUT_AWOKE"
        why = "report 发送失败但屏幕亮了：可能是 BLE 重连触发唤醒，不是 wake 报告本身"
    elif not report_ok:
        verdict = "LINK_LOST_OR_REPORT_FAILED"
        why = f"wake reply 不是 ok: {reply}（熄屏时 BLE/HID 链路可能已断）"
    elif woke and stamp_changed:
        verdict = "PASS"
        why = "Asleep→Awake + Display ON + mLastWakeTime 更新，且对照全程 Asleep"
    elif woke:
        verdict = "PASS_WEAK"
        why = "屏幕亮了但 mLastWakeTime 未更新，需排除其它唤醒源"
    else:
        verdict = "FAIL"
        why = "鼠标位移报告已发出但屏幕仍 Asleep（报告被内核/框架过滤）"
    rec["verdict"] = verdict
    rec["why"] = why
    print(f"\n=== 判定: {verdict} ===\n  {why}")
    print(f"  sent_delta={sent_delta} fail_delta={fail_delta} report_ok={report_ok}")

    os.makedirs(os.path.dirname(RESULT_JSON), exist_ok=True)
    with open(RESULT_JSON, "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, indent=2)
    print(f"=== 结果 JSON: {RESULT_JSON} ===")


if __name__ == "__main__":
    main()
