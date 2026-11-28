#!/usr/bin/env python3
"""
低 SPEED 精测：确定电脑侧 pointer.go 的 pixelsPerHidUnit 工作点。

全量标定 (calibrate.py) 显示 SPEED>=10 后被 Android 的
PointerVelocityControl(acceleration=3.0) 放大，SPEED>=40 甚至饱和，
不可预测。本脚本只在 SPEED=2 / 5 下扫 N，给出可线性外推的 k。

    python scripts/calibrate-focus.py
"""
import csv
import os
import statistics
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from calibrate import Board, DEFAULT_ADB, ROOT, linfit, measure, stable_cursor  # noqa: E402


def main():
    adb = os.environ.get("ADB", DEFAULT_ADB)
    port = os.environ.get("ESP_PORT", "COM7")
    subprocess.run([adb, "start-server"], capture_output=True, timeout=20)

    board = Board(port)
    rows = []
    try:
        for sp in (2, 5):
            for n in (50, 100, 200, 300, 400):
                r = measure(adb, board, n, 0, sp, f"s{sp}-N{n}")
                rows.append(r)
                print(f"  SPEED={sp:<2} N={n:<4}  ({r['x0']},{r['y0']}) -> "
                      f"({r['x1']},{r['y1']})  d={r['dpx']:<8} k={r['k']}  {r['error']}",
                      flush=True)
        for i in range(3):
            r = measure(adb, board, 200, 0, 2, f"repeat-s2-{i + 1}")
            rows.append(r)
            print(f"  repeat s2 #{i+1}      d={r['dpx']:<8} k={r['k']}  {r['error']}", flush=True)

        # 双向可预测性：正向 200 单位后，再反向 100 单位，看能否落在 100 单位的位置
        board.cmd("home", 0.9)
        a = stable_cursor(adb)
        board.cmd("move 200 0 2", 3.0)
        b = stable_cursor(adb)
        board.cmd("move -100 0 2", 2.0)
        c = stable_cursor(adb)
        if a and b and c:
            print(f"\n  回程: {a[0]:.1f} -> {b[0]:.1f} (+200) -> {c[0]:.1f} (-100)", flush=True)
            print(f"  期望 100 单位落点约 {b[0] - (b[0]-a[0])/2:.1f}，实测 {c[0]:.1f}，"
                  f"误差 {c[0] - (b[0] - (b[0]-a[0])/2):.1f}px", flush=True)
            rows.append(dict(tag="backtrack", dx=-100, dy=0, n=100, speed=2,
                             x0=round(b[0], 3), y0=round(b[1], 3),
                             x1=round(c[0], 3), y1=round(c[1], 3),
                             dpx=round(c[0] - b[0], 3), k=None, error=""))
        board.cmd("home", 0.9)
    finally:
        board.close()

    out = os.path.join(ROOT, "docs", "calibration-focus.csv")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    cols = ["tag", "dx", "dy", "n", "speed", "x0", "y0", "x1", "y1", "dpx", "k", "error"]
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)

    print("\n=== 低 SPEED 定稿 ===", flush=True)
    results = {}
    for sp in (2, 5):
        pairs = [(r["n"], r["dpx"]) for r in rows
                 if r["tag"].startswith(f"s{sp}-") and r["dpx"] is not None]
        k, b, r2 = linfit(pairs)
        ks = [r["k"] for r in rows if r["tag"].startswith(f"s{sp}-") and r["k"] is not None]
        results[sp] = (k, b, r2)
        print(f"  SPEED={sp}: d = {k:.5f} * N + {b:.3f}px   R2={r2:.6f}   "
              f"k范围 {min(ks):.4f}~{max(ks):.4f}", flush=True)
    rep = [r["k"] for r in rows if r["tag"].startswith("repeat-") and r["k"] is not None]
    if rep:
        print(f"  重复性 SPEED=2 N=200: k = {statistics.mean(rep):.5f} ± "
              f"{statistics.pstdev(rep):.5f}  (n={len(rep)})", flush=True)
    print(f"  CSV: {out}", flush=True)


if __name__ == "__main__":
    main()
