#!/usr/bin/env python3
"""P0-6: 逐键验证 ESP32 BLE HID 在 Android 上的按键映射。

复用方式（换 ROM / 换设备时直接重跑）：
    python scripts/p0-6-keys.py
    python scripts/p0-6-keys.py --keys volup,voldn,back,recents
    ESP32_PORT=COM7 ADB=<path> python scripts/p0-6-keys.py

三层取证，避免只靠目视：
  1) 内核层  getevent -l               -> EV_KEY 键名（确认 HID 报告真的到达）
  2) 框架层  dumpsys audio / window    -> streamVolume / mCurrentFocus 前后 diff
  3) UI 层   screencap                 -> 截图存档（给用户目视核对）

固件侧映射（src/command.cpp）：
    back       -> Consumer AC_BACK 0x0224
    recents    -> Keyboard Alt+Tab
    volup/dn   -> Consumer VOL_UP/VOL_DOWN 0x00E9/0x00EA
    homescreen -> Consumer AC_HOME 0x0223
    menu       -> Keyboard KEY_MENU 0x65
    key esc    -> Keyboard KEY_ESC 0x29（back 的备选）

注意：串口必须在 open() 之前把 DTR/RTS 置低，否则 CP210x 自动下载电路会复位板子。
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
    "ADB",
    os.path.join(WORKSPACE, "tools", "platform-tools", "adb.exe"),
)
PORT = os.environ.get("ESP32_PORT", "COM7")
OUT = os.environ.get(
    "P0_OUT", os.path.join(WORKSPACE, "tools", "p0-captures")
)
RESULT_JSON = os.path.join(ROOT, "docs", "p0-6-keys.json")


# --- adb helpers ------------------------------------------------------------
def adb(*args, timeout=45):
    return subprocess.run(
        [ADB, *args], capture_output=True, text=True, timeout=timeout
    ).stdout.replace("\r", "")


def sh(cmd, timeout=45):
    return adb("shell", cmd, timeout=timeout)


def volume():
    """ColorOS: STREAM_MUSIC streamVolume 0..160 (fine-grained)."""
    m = re.search(
        r"- STREAM_MUSIC:.*?streamVolume:(\d+)", sh("dumpsys audio"), re.S
    )
    return int(m.group(1)) if m else None


def focus():
    m = re.search(r"mCurrentFocus=Window\{([^}]*)\}", sh("dumpsys window"))
    if not m:
        return "?"
    parts = m.group(1).split()
    return parts[-1] if parts else "?"


def wakefulness():
    m = re.search(r"mWakefulness=(\w+)", sh("dumpsys power"))
    return m.group(1) if m else "?"


def reset_settings():
    """Put the phone into a known, repeatable state via adb (NOT our HID device).

    adb input is injected by InputManager and does not emit /dev/input/eventX
    events, so it cannot pollute the getevent evidence for the ESP32 board.
    """
    sh("input keyevent 3")  # KEYCODE_HOME -> launcher
    time.sleep(0.4)
    sh("am start -a android.settings.SETTINGS")
    time.sleep(1.3)


def shot(name):
    raw = subprocess.run(
        [ADB, "exec-out", "screencap", "-p"], capture_output=True, timeout=45
    ).stdout
    im = Image.open(io.BytesIO(raw)).convert("RGB")
    os.makedirs(OUT, exist_ok=True)
    im.save(os.path.join(OUT, "p0-6-" + name + ".png"))
    return im


# --- board serial -----------------------------------------------------------
class Board:
    def __init__(self, port):
        self.s = serial.Serial()
        self.s.port = port
        self.s.baudrate = 115200
        self.s.timeout = 0.1
        self.s.dtr = False   # MUST be set before open(), else CP210x resets ESP32
        self.s.rts = False
        self.s.open()
        self.s.reset_input_buffer()
        self.seq = 1

    def cmd(self, body, wait=0.9):
        cid = self.seq
        self.seq += 1
        self.s.write((f"{cid} {body}\n").encode())
        pattern = re.compile(rf"^{cid} (ok|err)\b", re.M)
        deadline = time.monotonic() + max(wait, 1.6)
        raw = ""
        # Poll until the matching reply arrives; a single read can race the
        # firmware's async reply and lose it (observed on voldn/menu/homescreen).
        while time.monotonic() < deadline:
            chunk = self.s.read(8192).decode("utf-8", "replace")
            if chunk:
                raw += chunk
                if pattern.search(raw):
                    break
            time.sleep(0.05)
        replies = [
            ln.strip()
            for ln in raw.splitlines()
            if re.match(rf"^{cid} (ok|err)\b", ln.strip())
        ]
        return cid, replies

    def close(self):
        self.s.close()


# --- getevent listener ------------------------------------------------------
class EvtListener:
    def __init__(self):
        self.q = queue.Queue()
        self.p = subprocess.Popen(
            [ADB, "shell", "getevent", "-l"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        threading.Thread(target=self._reader, daemon=True).start()
        time.sleep(0.6)  # let "add device" lines flush

    def _reader(self):
        for line in self.p.stdout:
            self.q.put(line.rstrip())

    def drain(self):
        time.sleep(0.35)
        try:
            self.p.terminate()
        except Exception:
            pass
        time.sleep(0.2)
        lines = []
        while not self.q.empty():
            lines.append(self.q.get())
        return lines


# KeyGestureController 的权威语义（dumpsys input 实测值，ColorOS 16 / Android 16）。
# focus 不能判定 recents：Overview 窗口归属 Launcher，mCurrentFocus 仍是 Launcher。
EXPECT_GESTURE = {
    "volup":      "KEY_GESTURE_TYPE_VOLUME_UP",
    "voldn":      "KEY_GESTURE_TYPE_VOLUME_DOWN",
    "back":       "KEY_GESTURE_TYPE_BACK",
    "recents":    "KEY_GESTURE_TYPE_RECENT_APPS_SWITCHER",
    "key esc":    "KEY_GESTURE_TYPE_CLOSE_ALL_DIALOGS",
    "menu":       None,  # KEY_COMPOSE -> Generic.kl key 127 MENU；界面无菜单时无可见行为
    "homescreen": None,  # KEY_HOMEPAGE -> HOME 走 KeyEvent(scanCode=172)，不在 KeyGestureEvent
}


# --- cases ------------------------------------------------------------------
# name -> (command, reset?, measure, screenshot?, note)
CASES = [
    ("volup",      "volup",      False, "volume", True,  "Consumer VOL_UP 0x00E9"),
    ("voldn",      "voldn",      False, "volume", False, "Consumer VOL_DOWN 0x00EA（volup 对照）"),
    ("back",       "back",       True,  "focus",  True,  "Consumer AC_BACK 0x0224"),
    ("key esc",    "key esc",    True,  "focus",  False, "Keyboard ESC（back 备选）"),
    ("recents",    "recents",    True,  "focus",  True,  "Keyboard Alt+Tab"),
    ("menu",       "menu",       True,  "focus",  True,  "Keyboard KEY_MENU（recents 备选）"),
    ("homescreen", "homescreen", True,  "focus",  True,  "Consumer AC_HOME 0x0223"),
]


def gestures():
    """KeyGestureController 里近期 KeyGestureEvent 的类型名（框架层权威语义）。"""
    return sorted(set(re.findall(
        r"keyGestureType = (KEY_GESTURE_TYPE_\w+)", sh("dumpsys input")
    )))


def measure(kind):
    if kind == "volume":
        return {"streamVolume": volume()}
    return {"focus": focus()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keys", help="comma-separated subset of case names")
    args = ap.parse_args()
    wanted = set(args.keys.split(",")) if args.keys else None

    print("=== 设备 ===")
    print("  " + adb("devices").strip().replace("\n", " | "))
    print(f"  初始: wakefulness={wakefulness()} volume={volume()} focus={focus()}")

    board = Board(PORT)
    results = []
    shots = []

    for name, body, do_reset, kind, do_shot, note in CASES:
        if wanted and name not in wanted:
            continue
        if do_reset:
            reset_settings()
        before = measure(kind)
        g_before = gestures()

        ev = EvtListener()
        cid, replies = board.cmd(body)
        time.sleep(0.9)
        lines = ev.drain()
        after = measure(kind)
        g_after = gestures()
        g_new = [g for g in g_after if g not in g_before]

        keys = [
            ln.strip()
            for ln in lines
            if re.search(r"/dev/input/event(13|14):.*EV_KEY", ln)
            and ln.strip().endswith("DOWN")   # not "in": KEY_VOLUMEDOWN contains DOWN
        ]
        # de-duplicate identical DOWN lines (Linux repeats are separate reports)
        keys = list(dict.fromkeys(keys))

        rec = {
            "case": name,
            "command": body,
            "id": cid,
            "reply": replies,
            "before": before,
            "after": after,
            "ev_key": keys,
            "gestures": g_after,
            "gestures_new": g_new,
            "note": note,
        }
        results.append(rec)

        expect = EXPECT_GESTURE.get(name)
        hit = (expect in g_after) if expect else None
        print(f"\n--- {name}  [{body}] ---")
        print(f"  reply  : {replies}")
        print(f"  {kind}: {before} -> {after}")
        print(f"  EV_KEY : {keys if keys else '(无)'}")
        print(f"  gesture: 期望={expect or 'n/a'} 命中={hit if expect else 'n/a'} 新增={g_new}")

        if do_shot:
            im = shot(name.replace(" ", "_"))
            shots.append((name, im))

    board.close()

    # --- composite screenshot ------------------------------------------------
    if shots:
        thumbs = []
        for name, im in shots:
            t = im.copy()
            t.thumbnail((300, 660))
            thumbs.append((name, t))
        w = sum(t.width for _, t in thumbs)
        h = max(t.height for _, t in thumbs) + 28
        canvas = Image.new("RGB", (w, h), "white")
        x = 0
        for name, t in thumbs:
            canvas.paste(t, (x, 28))
            x += t.width
        # labels drawn with default font (ASCII only, keeps it dependency-free)
        from PIL import ImageDraw
        d = ImageDraw.Draw(canvas)
        x = 0
        for name, t in thumbs:
            d.text((x + 4, 8), name, fill="black")
            x += t.width
        path = os.path.join(OUT, "p0-6-composite.png")
        canvas.save(path)
        print(f"\n=== 拼图: {path} ===")

    os.makedirs(os.path.dirname(RESULT_JSON), exist_ok=True)
    if wanted and os.path.exists(RESULT_JSON):
        # Subset runs merge into the existing report instead of clobbering it.
        with open(RESULT_JSON, encoding="utf-8") as f:
            old = json.load(f)
        merged = {r["case"]: r for r in old}
        for r in results:
            merged[r["case"]] = r
        results = list(merged.values())
    with open(RESULT_JSON, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"=== 结果 JSON: {RESULT_JSON} ===")

    # --- verdict -------------------------------------------------------------
    # mCurrentFocus is NOT a reliable oracle for recents: the Overview window
    # belongs to Launcher, so its name looks identical to "back to home".
    print("\n=== 判定（以 EV_KEY + KeyGestureEvent 为准，focus 仅参考）===")
    by = {r["case"]: r for r in results}
    for name in ("volup", "voldn", "back", "recents", "key esc", "menu", "homescreen"):
        if name not in by:
            continue
        r = by[name]
        ev = bool(r["ev_key"])
        expect = EXPECT_GESTURE.get(name)
        # Legacy records (from a subset run) may lack gesture evidence.
        ges = (expect in r["gestures"]) if (expect and "gestures" in r) else None
        if name in ("volup", "voldn"):
            d = r["after"]["streamVolume"] - r["before"]["streamVolume"]
            vol_ok = (d > 0) if name == "volup" else (d < 0)
            extra = f"deltaVol={d:+d}"
        else:
            vol_ok, extra = True, ""
        ok = ev and vol_ok and (ges is not False)
        verdict = "PASS" if ok else "CHECK"
        keynames = ",".join(k.split()[-2] for k in r["ev_key"]) or "none"
        print(f"  {name:10s} {verdict:5s} EV_KEY={keynames:22s} "
              f"gesture={ges if expect else 'n/a'}  {extra}")


if __name__ == "__main__":
    main()
