# pixelsPerHidUnit 标定报告（OPPO Find X7 Ultra / ColorOS 16）

> **实现说明（2026-11-28）**：本文写于「移植上游 Go daemon」阶段，文中的
> `pointer.go` / `Span{W,H}` 指上游 Go 实现的口径。**当前工程已改为纯 Python**，
> 实际落地在 `host/pointer.py` + `host/config.py`（`PIXELS_PER_HID_UNIT`、
> `SPAN_W=530` / `SPAN_H=1166`、`DEFAULT_SPEED=2`）。标定数值与结论不变。

**结论先行**：在 `STEP=2`、`STEP_MS=8`、逻辑分辨率 1080×2376 下，

> **d(px) = 2.03973 × N(HID 单位) − 0.877 px**
> **pixelsPerHidUnit ≈ 2.038**，R² = 0.999986，重复性 ±0.005，回程误差 0.0 px。

对应电脑侧 `pointer.go` 的 **`Span{W: 530, H: 1166}`**（整屏宽/高对应的 HID 单位数）。

---

## 1. 方法：坐标其实是程序可读的

上一版 P0 报告里写"只能目视标定"是**错误结论**，原因是当时 grep 的关键词没覆盖
`hoveringPointers` 字段。实际 `dumpsys input` 在 Gesture Monitor 的
`mDeviceStates` 里记录了**实时鼠标指针坐标**：

```
3 : name='[Gesture Monitor] OplusExInputReceiver1', ...,
    mDeviceStates=16:[touchingPointers=[], ...,
    hoveringPointers=[Pointer(id=0, MOUSE) at (438.158, 0)], ...]
```

- 归零 `home` → `(0.0, 0.0)`；`move 200 0 10` → `(438.158, 0.0)`；再 `home` → `(0.0, 0.0)`。
- 10 个 monitor 上报同一坐标，取第一个即可，精度到 0.001 px。
- 与 `SurfaceFlinger` 的 `Sprite#546`（72×72 光标图层，`toDisplayTransform tx=519.3`）相互印证。
- 反向对照：`screencap` 确实抓不到光标层；开发者选项「指针位置」叠加层只显示
  **触摸**的 `dX/dY/Xv/Yv`，鼠标不更新它（截图里全是 0.0）。所以目视请看手机屏幕上
  的白色箭头光标本身，数值以 `dumpsys` 为准。

工具：`scripts/calibrate.py`（全量）、`scripts/calibrate-focus.py`（低 SPEED 精测）。
两者都通过 `home → move N 0 SPEED → 读坐标` 取 `k = Δx / N`，并连续两次读数相同才
确认移动结束。

## 2. 环境

| 项 | 值 |
|---|---|
| 板子 | ESP32-WROOM-32E (D0WD-V3)，固件 `esp32-wroom32e fw 0.1.0` |
| 手机 | OPPO Find X7 Ultra / PHY110 / Android 16 (SDK 36) / ColorOS 16.0.10.500 |
| 屏幕 | 物理 1440×3168，逻辑 **1080×2376** |
| 输入设备 | `event13 "ESP32 Agent 948C Mouse"`：`REL_X/REL_Y/REL_WHEEL/REL_HWHEEL`，`input props: <none>` |
| 系统参数 | `pointer_speed=0`，`PointerVelocityControlParameters: scale=1.0, acceleration=3.0, lowThreshold=500, highThreshold=3000` |
| 内核 | HID 单位 → `EV_REL` **1:1**（`getevent` 实测 `REL_X 00000005`），加速只发生在框架层 |

## 3. 全量标定（`calibrate.py`，原始数据在 `calibration-results.csv`）

### A. 默认 SPEED=10 的线性度

| N | 落点 x (px) | k |
|---|---|---|
| 25 | 65.090 | 2.604 |
| 50 | 144.342 | 2.887 |
| 100 | 236.465 | 2.365 |
| 150 | 336.245 | 2.242 |
| 200 | 442.096 | 2.210 |
| 300 | 635.188 | 2.117 |
| 400 | 851.505 | 2.129 |

拟合 `d = 2.05027·N + 28.479px`，R²=0.998947，但 k 随 N 从 2.89 漂到 2.12，
**有约 28 px 的固定起步偏置**，小 N 时相对误差很大。

### B. 加速曲线（N=100 扫 SPEED）

| SPEED | 落点 x (px) | k |
|---|---|---|
| 1 | 204.199 | 2.042 |
| 2 | 204.150 | 2.042 |
| 5 | 200.606 | 2.006 |
| 10 | 218.138 | 2.181 |
| 20 | 365.175 | 3.652 |
| 40 | 532.310 | 5.323 |
| 60 | 365.130 | 3.651 |
| 80 | 532.310 | 5.323 |

> 注：固件 `constrain(SPEED, 1, 40)`，所以 60/80 实际被夹到 40；这两行与
> 40 行的差异来自时序/合并报告，**不能当作独立数据点**。

**根因**：`STEP_MS=8` 固定，velocity = SPEED / 8ms。
`SPEED=2 → 250 单位/s < lowThreshold=500` → `scale=1.0`；
`SPEED=10 → 1250 单位/s` 进入加速区；`SPEED≥20` 严重放大并饱和。
所以 k 不是常数，而是 SPEED 的函数。

### C/D/E. 其它

- Y 方向（SPEED=10）：N=100 → 227.023 px (k=2.270)，N=200 → 438.529 px (k=2.193)，与 X 同量级。
- 累积（不归零）：`+200 单位` → 437.815 px (k=2.189)，再 `+100 单位` → 245.433 px (k=2.454)。
  第二段 k 偏高，正是"每条新命令开头 ~28 px 偏置"再次出现。
- 重复性（SPEED=10, N=200）：k = 2.193 / 2.209 / 2.536 → **均值 2.313 ± 0.158**，噪声明显。

**结论：SPEED=10 不可用于瞄准。**

## 4. 低 SPEED 精测（`calibrate-focus.py`，原始数据在 `calibration-focus.csv`）

| N | SPEED=2 落点 (px) | k | SPEED=5 落点 (px) | k |
|---|---|---|---|---|
| 50 | 102.075 | 2.0415 | 105.333 | 2.1067 |
| 100 | 202.067 | 2.0207 | 200.646 | 2.0065 |
| 200 | 406.218 | 2.0311 | 410.295 | 2.0515 |
| 300 | 612.451 | 2.0415 | 615.735 | 2.0525 |
| 400 | 814.519 | 2.0363 | 813.109 | 2.0328 |

```
SPEED=2 : d = 2.03973 * N - 0.877px    R2=0.999986   k 2.0207~2.0415
SPEED=5 : d = 2.03512 * N + 1.649px    R2=0.999864   k 2.0065~2.1067
重复性 SPEED=2 / N=200 : k = 2.03803 ± 0.00491  (n=3)
回程   : 0.0 -> 408.3 (+200) -> 204.2 (-100)，期望 204.2，误差 0.0px
```

截距 ≈0、R²≈1、重复性极稳、**双向对称无累积误差**。这就是可用工作点。
`SPEED=5` 也接近线性但噪声略宽，作为"速度优先"备选档；`SPEED=2` 为默认。

### 为什么这是速度下限

要移动 `N` 个 HID 单位而不触发加速，总耗时 ≈ `N × STEP_MS / STEP`。
`STEP=2 / 8ms` → 4 ms/单位；跨整屏 530 单位约 2.1 s，加上 Y 方向最坏约 6.8 s。
这是 `PointerVelocityControl` 的硬约束，不能用"减少 report 数、增大间隔"绕开
（velocity 不变则总时间不变）。要更快只能换 Digitizer 绝对触控或 root 改系统参数，
两者都不在当前方案内。

## 5. 落地：`src/config.h` 与 Go `pointer.go`

### 固件（已改）

`src/config.h` 的 `STEP` 由 **10 → 2**。上游 `pointer.go` 的 `moveXY` 发的是
`move %d 0`（不带 SPEED），所以这个默认值就是电脑侧实际拿到的速度，
**Go CLI / MCP / ble-probe 一行都不用改**。显式 SPEED（1–40）仍可覆盖，供标定与跨 ROM 适配。

### 电脑侧 `Span` 换算

`pointer.go` 的 `Span` 是"整屏对应的 HID 单位数"，`dx(x) = clamp(x,0,1) * Span.W`：

```
Span.W = 1080 / 2.03803 = 529.9  -> 530
Span.H = 2376 / 2.03803 = 1165.8 -> 1166
```

与 `FinishCalibration()` 的口径一致：
`CalibrationMove=200` 时归一化落点 `x = 408.3/1080 = 0.3781`，
`Span.W = 200 / 0.3781 = 529` ✅。

### 必须跳过 `Calibrate()`

上游 `Pointer.Calibrate()` 靠 `findPointer()` **在视频帧里找鼠标光标**来拟合 Span。
但 Android 的 `screencap` / scrcpy 抓不到 PointerController 光标层（本报告 §1、
`p0-findings.md` 坑 2 已实测），所以它必然返回 `ErrNotFound`。

P1 改造点（[PORTING.md](PORTING.md)）：

1. 按设备/ROM 预设 `Span{530, 1166}`，`New()` 时直接载入，**不要调 `Calibrate()`**。
2. 保留 `remember()` / `Fix()` 的在线落点校正（`AimTolerance=0.008` ≈ 8.6 px，
   远大于实测 ±1 px 噪声，够用）。
3. `RehomeEvery=10` 可放宽（实测回程 0 误差），减少归零带来的等待。
4. `FreshWait=3s` / `ChangeWait=5s` 是针对 iOS AirPlay 的；Android scrcpy
   35–70 ms，可大幅下调。

## 6. 跨 ROM 复跑

`pixelsPerHidUnit` 依赖 `pointer_speed`（用户可调）与 ROM 的
`PointerVelocityControlParameters`，**换设备/换 ROM/用户改了指针速度都要重测**：

```bash
# 全量（含加速曲线）
python scripts/calibrate.py --shots
# 低 SPEED 定稿（推荐，约 2 分钟）
python scripts/calibrate-focus.py
# 指定串口/adb
python scripts/calibrate-focus.py --port COM7 --adb /path/to/adb.exe
```

注意脚本打开串口**之前**会置 `dtr=False; rts=False`，否则 CP210x 自动下载电路会
复位板子、HID 未订阅导致 `err Bluetooth HID report failed`（见 `p0-findings.md` 坑 1）。

产出的 CSV / JSON / 叠加层截图分别在 `docs/calibration-*.csv|json` 与
`tools/p0-captures/calibration-visual.png`。

## 7. E8：漂移告警、定期复标与换机/换分辨率提示（2026-11-28）

`host/calibration_health.py` 把上面「跨 ROM 复跑」的提醒做成**自动检测**，
且不碰 `docs/calibration-*.csv/json`（正式证据保持只读）：

- **口径区分**：正式 `k=2.03973`（STEP=2，R²=0.999986）是唯一判定基准；
  `calibrate.py --quick` 的 k≈2.15 是不同 SPEED 的链路自检值，`assess()` 只给
  `warn` 并说明「口径不同，轻微偏差属预期」，不判失败。
- **三级漂移**：`|Δk| < 0.05` → `ok`；`0.05 ~ 0.15` → `warn`；`≥ 0.15` →
  `drift` + 要求复标。阈值可用   `ANDROID_AGENT_CALIBRATION_{WARN_DELTA,DRIFT_DELTA}` 调整。
- **定期复标**：以 `calibration-focus.csv` 的 mtime 为标定日期，超过
  `ANDROID_AGENT_CALIBRATION_MAX_AGE_DAYS`（默认 30 天）提示复标。
- **换机 / 换分辨率**：只读 `adb shell wm size`（优先 `Override size`）与
  `getprop ro.product.model`，和 `AGENT_HOME/calibration-meta.json` 里的基线比较；
  机型或分辨率变化会明确提示「HID 坐标会整体偏斜，必须重新标定并同步
  `host/config.py` 的 `SCREEN_W/H`」。`FrameSource` 侧 `video_status` 也会报告
  `sourceResolution` / `resolutionMismatch`，不再静默缩放。
- **入口**：`python -m host.calibration_health`（只读评估，首次自动写基线）、
  `--record` 强制重记基线、`--no-adb` 离线；daemon 启动时把 hints 写到 stderr；
  `device_info.calibration` 与 `calibrate.health` 会带上同一份评估。
- **离线覆盖**：`scripts/e-probe.py` 用注入的 `now` / `probe` / meta 断言
  ok/warn/drift/换机/换分辨率/过期全部分支（84/84）。

真机（2026-11-28，PHY110 / Override 1080×2376）：基线写入
`calibration-meta.json`，`ageDays=0.7`、`recalibrate=false`。
