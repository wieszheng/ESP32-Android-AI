#!/usr/bin/env python3
"""
标定 ESP32-WROOM-32E BLE HID 相对鼠标的 pixelsPerHidUnit。

原理
----
Android 的 `dumpsys input` 在 Gesture Monitor 的 mDeviceStates 里记录
**实时鼠标指针坐标**：

    hoveringPointers=[Pointer(id=0, MOUSE) at (438.158, 0)]

因此不需要目视估像素、不需要 OCR、也不依赖 screencap
（screencap 抓不到系统 PointerController 的光标层）。

每组的测量方式：
    home            -> 指针 clamp 到 (0, 0)，读 x0
    move N 0 SPEED  -> 发 N 个 HID 单位，读 x1
    k = (x1 - x0) / N  即 pixelsPerHidUnit

注意：N 是 **HID 单位总数**（不是像素），SPEED 是每个 HID report 携带的
单位数，pace.c 会把 N 拆成 ceil(N / SPEED) 个 report。
框架层 PointerVelocityControl(acceleration=3.0) 会按速度放大位移，
所以 k 是 SPEED 的函数，本脚本会一并量出。

用法
----
    python scripts/calibrate.py                  # 全量
    python scripts/calibrate.py --quick         # 只跑核心组
    python scripts/calibrate.py --port COM7 --shots
"""
import argparse
import csv
import io
import json
import os
import re
import statistics
import subprocess
import sys
import time

try:
    import serial
except ImportError:
    sys.exit("需要 pyserial: python -m pip install pyserial")

# Single-project layout: scripts/ lives at the repo root, so ROOT is the
# project root and tools/ + docs/ are its direct children.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_ADB = os.path.join(ROOT, "tools", "platform-tools", "adb.exe")
CAPTURE_DIR = os.path.join(ROOT, "tools", "p0-captures")

HOVER = re.compile(r"hoveringPointers=\[([^\]]*)\]")
AT = re.compile(r"MOUSE\)\s*at\s*\(([-\d.]+),\s*([-\d.]+)\)")


def sh(adb, cmd, timeout=35):
    p = subprocess.run([adb, "shell", cmd], capture_output=True, text=True, timeout=timeout)
    return p.stdout.replace("\r", "")


def cursor(adb):
    """返回 (x, y)；多个 monitor 上报同一坐标，取第一个。"""
    pts = []
    for m in HOVER.finditer(sh(adb, "dumpsys input")):
        pts += [(float(a), float(b)) for a, b in AT.findall(m.group(1))]
    return pts[0] if pts else None


def open_serial(port):
    """必须在 open() 之前把 dtr/rts 置低，否则 CP210x 自动下载电路会复位板子。"""
    s = serial.Serial()
    s.port = port
    s.baudrate = 115200
    s.timeout = 0.1
    s.dtr = False
    s.rts = False
    s.open()
    s.reset_input_buffer()
    return s


class Board:
    def __init__(self, port):
        self.s = open_serial(port)
        self.n = 100

    def cmd(self, line, wait=0.9):
        self.n += 1
        full = f"{self.n} {line}"
        self.s.write((full + "\n").encode())
        time.sleep(wait)
        reply = self.s.read(8192).decode("utf-8", "replace")
        bad = [l.strip() for l in reply.splitlines() if "err " in l and "=>" not in l]
        return reply, bad

    def close(self):
        self.s.close()


def settle_wait(n, speed):
    """report 越多给越长的等待；随后用连续两次相同读数确认移动已结束。"""
    reports = max(1, (n + speed - 1) // speed)
    return min(6.0, 0.55 + reports * 0.035)


def stable_cursor(adb, timeout=7.0):
    """等指针静止：连续两次 readings 相同才返回。"""
    last, t0 = None, time.time()
    while time.time() - t0 < timeout:
        c = cursor(adb)
        if c is not None and c == last:
            return c
        last = c
        time.sleep(0.35)
    return last


def measure(adb, board, dx, dy, speed, tag, shots=False):
    """归零 -> 移动 -> 读坐标，返回一条记录。"""
    r, bad = board.cmd("home", 0.9)
    x0 = stable_cursor(adb)
    n = dx if dx else dy
    wait = settle_wait(n, speed)
    r2, bad2 = board.cmd(f"move {dx} {dy} {speed}", wait)
    x1 = stable_cursor(adb)
    bad = bad + bad2
    if x0 is None or x1 is None:
        return dict(tag=tag, dx=dx, dy=dy, n=n, speed=speed,
                    x0=None, y0=None, x1=None, y1=None, dpx=None, k=None, error="no cursor")
    dpx = (x1[0] - x0[0]) if dx else (x1[1] - x0[1])
    rec = dict(tag=tag, dx=dx, dy=dy, n=n, speed=speed,
               x0=round(x0[0], 3), y0=round(x0[1], 3),
               x1=round(x1[0], 3), y1=round(x1[1], 3),
               dpx=round(dpx, 3), k=round(dpx / n, 5) if n else None,
               error=";".join(bad) if bad else "")
    if shots:
        try:
            from PIL import Image
            raw = subprocess.run([adb, "exec-out", "screencap", "-p"],
                                 capture_output=True, timeout=40).stdout
            im = Image.open(io.BytesIO(raw)).convert("RGB")
            rec["_image"] = im.crop((0, 0, min(1080, im.width), min(200, im.height)))
        except Exception:
            rec["_image"] = None
    return rec


def linfit(pairs):
    """最小二乘 y = k*x + b，返回 (k, b, r2)。"""
    if len(pairs) < 2:
        return None, None, None
    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    mx, my = statistics.mean(xs), statistics.mean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return None, None, None
    k = sum((x - mx) * (y - my) for x, y in pairs) / sxx
    b = my - k * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (k * x + b)) ** 2 for x, y in pairs)
    r2 = 1 - ss_res / ss_tot if ss_tot else 1.0
    return k, b, r2


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default=os.environ.get("ESP_PORT", "COM7"))
    ap.add_argument("--adb", default=os.environ.get("ADB", DEFAULT_ADB))
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--shots", action="store_true", help="保存叠加层截图用于目视核对")
    ap.add_argument("--out", default=os.path.join(ROOT, "docs", "calibration-results.csv"))
    args = ap.parse_args()

    if not os.path.exists(args.adb):
        sys.exit(f"adb 不存在: {args.adb}")
    subprocess.run([args.adb, "start-server"], capture_output=True, timeout=20)
    os.makedirs(os.path.dirname(args.out), exist_ok=True)

    board = Board(args.port)
    rows, visuals = [], []
    try:
        def run(tag, dx, dy, speed, shot=False):
            rec = measure(args.adb, board, dx, dy, speed, tag, shots=args.shots and shot)
            rows.append(rec)
            print(f"  {tag:<22} N={rec['n']:<4} SPEED={speed:<4} "
                  f"({rec['x0']},{rec['y0']}) -> ({rec['x1']},{rec['y1']})  "
                  f"d={rec['dpx']}  k={rec['k']}  {rec['error']}", flush=True)
            if rec.get("_image") is not None:
                visuals.append((tag, rec["_image"]))
            return rec

        print("=== A. 线性度（SPEED=10）===", flush=True)
        ns = [25, 50, 100, 200, 300] if args.quick else [25, 50, 100, 150, 200, 300, 400]
        for n in ns:
            run(f"linear-N{n}", n, 0, 10, shot=(n in (100, 200)))

        print("\n=== B. 加速曲线（N=100，扫 SPEED）===", flush=True)
        speeds = [2, 5, 10, 20, 40] if args.quick else [1, 2, 5, 10, 20, 40, 60, 80]
        for sp in speeds:
            run(f"speed-{sp}", 100, 0, sp)

        print("\n=== C. Y 方向（SPEED=10）===", flush=True)
        for n in ([100, 200] if not args.quick else [100]):
            run(f"vertical-N{n}", 0, n, 10)

        print("\n=== D. 累积误差（不归零，连走两段）===", flush=True)
        board.cmd("home", 0.9)
        a = stable_cursor(args.adb)
        r, bad = board.cmd("move 200 0 10", settle_wait(200, 10))
        b = stable_cursor(args.adb)
        r2, bad2 = board.cmd("move 100 0 10", settle_wait(100, 10))
        c = stable_cursor(args.adb)
        if a and b and c:
            d1, d2 = b[0] - a[0], c[0] - b[0]
            print(f"  段1 200单位 -> {d1:.3f}px (k={d1/200:.5f}), "
                  f"段2 100单位 -> {d2:.3f}px (k={d2/100:.5f}), "
                  f"合计 {c[0]:.3f}px", flush=True)
            rows.append(dict(tag="cumulative", dx=300, dy=0, n=300, speed=10,
                             x0=round(a[0], 3), y0=round(a[1], 3),
                             x1=round(c[0], 3), y1=round(c[1], 3),
                             dpx=round(d1 + d2, 3), k=round((d1 + d2) / 300, 5),
                             error=f"seg1={d1:.3f} seg2={d2:.3f}"))

        print("\n=== E. 重复性（N=200 SPEED=10 ×3）===", flush=True)
        for i in range(2 if args.quick else 3):
            run(f"repeat-{i+1}", 200, 0, 10)
        board.cmd("home", 0.9)
    finally:
        board.close()

    # 先算结论，再落盘：全程 no cursor 时绝不覆盖既有标定证据
    lin = [(r["n"], r["dpx"]) for r in rows if r["tag"].startswith("linear-") and r["dpx"] is not None]
    k, b, r2 = linfit(lin)
    ks = [r["k"] for r in rows if r["tag"].startswith("linear-") and r["k"] is not None]
    rep = [r["k"] for r in rows if r["tag"].startswith("repeat-") and r["k"] is not None]
    if k is None:
        print("\n=== 结论 ===", flush=True)
        print("  线性拟合失败：全程 no cursor，没有有效落点。", flush=True)
        print("  常见原因：Android HOGP 未连接 / 屏幕熄灭 / hoveringPointers 读不到；", flush=True)
        print("  请确认蓝牙已连接、屏幕点亮后重跑。", flush=True)
        print("  未覆盖 calibration-results.csv / calibration-summary.json，保留上次有效标定。", flush=True)
        raise SystemExit(2)

    # 落盘 CSV
    cols = ["tag", "dx", "dy", "n", "speed", "x0", "y0", "x1", "y1", "dpx", "k", "error"]
    with open(args.out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)

    print("\n=== 结论 ===", flush=True)
    print(f"  线性拟合 (SPEED=10): k = {k:.5f} px/HID单位, b = {b:.3f}px, R2 = {r2:.6f}", flush=True)
    if ks:
        print(f"  各 N 的 k 范围    : {min(ks):.5f} ~ {max(ks):.5f}", flush=True)
    if rep:
        print(f"  重复性 (N=200)    : k = {statistics.mean(rep):.5f} ± {statistics.pstdev(rep):.5f}", flush=True)
    print(f"  CSV: {args.out}", flush=True)

    summary = dict(k_speed10=k, intercept=b, r2=r2,
                   k_range=[min(ks), max(ks)] if ks else None,
                   repeat_mean=statistics.mean(rep) if rep else None,
                   repeat_std=statistics.pstdev(rep) if rep else None,
                   rows=len(rows))
    with open(os.path.join(os.path.dirname(args.out), "calibration-summary.json"),
              "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)

    if visuals and args.shots:
        try:
            from PIL import Image, ImageDraw
            os.makedirs(CAPTURE_DIR, exist_ok=True)
            h = 200
            canvas = Image.new("RGB", (1080, h * len(visuals) * 2), "white")
            d = ImageDraw.Draw(canvas)
            for i, (tag, crop) in enumerate(visuals):
                big = crop.resize((1080, h * 2 - 22))
                y = i * (h * 2)
                d.text((8, y + 3), tag, fill="black")
                canvas.paste(big, (0, y + 22))
            out = os.path.join(CAPTURE_DIR, "calibration-visual.png")
            canvas.save(out)
            print(f"  叠加层截图: {out}", flush=True)
        except Exception as e:
            print(f"  截图拼接跳过: {e}", flush=True)


if __name__ == "__main__":
    main()
