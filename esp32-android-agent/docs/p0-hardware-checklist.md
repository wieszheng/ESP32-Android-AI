# P0 真机验证清单

目标：在写任何 Agent 逻辑之前，先证明「电脑 → BLE 命令 → ESP32-S3 → BLE HID → Android」这条链路可用，并测出相对鼠标的换算参数。这一关过不了，后面所有坐标逻辑都不成立。

## 准备

- XIAO ESP32-S3（普通版，8 MB PSRAM）或同等 ESP32-S3
- Android 手机（建议 Android 10–16 各选一台，覆盖不同 ROM 的鼠标加速曲线）
- 板子独立 USB 电源（BLE HID 模式下手机不给它供电）
- `adb` 可用，手机开启开发者选项 / USB 调试
- 刷机：`firmware/flash.sh --ble-hid --build-only`（按 `firmware/PORTING.md` 裁剪后再刷）

## 1. 配对

1. 板子上电。**3 分钟内**在 Android「设置 → 蓝牙 → 配对新设备」里找到 `ESP32 Agent XXXX` 并配对。
2. 电脑侧 `androidagent pair` 走应用层 X25519 配对（与系统蓝牙配对是两条独立链路）。
3. 确认 `device_info` 里 `cmd: ok` 与 `hid: ok` 同时成立。

> 若配对窗口错过：拔插板子电源重新计时。系统蓝牙「忘记此设备」不会重开窗口。

## 2. 确认 HID 设备类型（最关键）

```bash
bash scripts/p0-probe.sh [设备序列号]
```

或手工：

```bash
adb shell getevent -i
```

**期望**：板子被识别为鼠标，事件集里是 `REL_X` / `REL_Y` / `REL_WHEEL` + `BTN_LEFT` / `BTN_RIGHT` / `BTN_MIDDLE`。

**如果看到 `ABS_MT_POSITION_X`**：说明 ROM 把它当绝对触控设备了 —— 记录机型与 Android 版本，这反而可能是好事，但仍需验证坐标映射是否线性。

**如果既无 REL 也无 ABS**：BLE HID 没被系统接管，重新配对，检查 report descriptor 是否被 ROM 屏蔽。

> 结论对齐：社区实测多数 Android/HarmonyOS **不认 Generic Desktop 下的绝对鼠标**，绝对坐标应走 Digitizer `0x0D`，但兼容性因 ROM 而异。因此本项目默认走相对鼠标 + 归零校准，不把 Digitizer 当默认假设。

## 3. 测鼠标加速曲线

从电脑侧依次发送 `move` 命令，每次记录屏幕指针的实际像素位移（可用 `adb exec-out screencap -p` 取帧，或开启「开发者选项 → 指针位置」直接读坐标）：

| 测试 | 命令 | 记录 |
|---|---|---|
| 单次小位移 | `move 8 0` × 20 次 | 平均像素 / HID 单位 |
| 单次大位移 | `move 100 0` × 20 次 | 平均像素 / HID 单位 |
| 快速连续 | `move 8 0` 无间隔 × 20 | 是否出现非线性加速 |
| 慢速连续 | `move 8 0` 间隔 8–20 ms × 20 | 是否保持线性 |

**判定**：若大小位移的比值明显 ≠ 1，说明 ROM 有加速曲线。此时动作层必须**慢速、分步**移动（每 report 8–20 ms，单次 ≤ 8 HID 单位），禁用一次性大 delta。把慢速档的 `pixelsPerHidUnit` 写入 `calibration-<board>.json`（默认起点约 2.5）。

## 4. 验证归零（Home-to-Target）

1. 连发 40 次 `move -127 -127`，每次间隔约 20 ms。
2. 取帧确认指针停在左上角且**连续 3 次不再移动**（说明已顶到边界）。
3. 用测得的 `pixelsPerHidUnit` 慢速滑到屏幕中心，记录落点误差。
4. 重复 20 次，统计误差分布 → 这就是 `pointer.go` 里 `seen` 落点线性拟合的输入。

## 5. 逐项动作验证

| 动作 | 命令 | 通过标准 |
|---|---|---|
| 点击 | `click` | 目标控件被激活 |
| 长按 | `press` → 等待 → `release` | 出现上下文菜单 |
| 滑动/拖拽 | `press` → paced `move` → `release` | 列表按手指距离移动且**停止后不惯性滑动** |
| 快速轻扫 | `flick DX DY SPEED` | 从底部 Home bar 能回桌面 |
| 滚轮 | `scroll A B` | 列表滚动 |
| 输入 | `type "hello"` | ASCII 正确进入焦点框 |
| 组合键 | `key ctrl+a`、`key backspace` | 生效（部分 ROM 对 BLE 修饰键支持有差异，需记录） |
| 系统键 | Consumer Control HOME / BACK / RECENTS | Android 应响应（iOS 会忽略蓝牙 Home 键，这是 Android 的优势） |
| 断链 | 关闭板子蓝牙 | 所有按键立即释放，重连后指针归零 |

## 6. 取帧链路验证

```bash
adb devices
scrcpy --no-display --max-size 1080 --bit-rate 4M   # 或 P1 用 adb exec-out screencap -p
```

- 确认普通页面能正常取到画面（35–70 ms）。
- 打开一个银行 / 支付 App 或 DRM 视频页，确认**黑屏是预期行为**，不要试图绕过。
- 确认旋转屏幕后宽高变化能被 `FrameSource` 感知（坐标换算基于当前截图尺寸，不是固定分辨率）。

## 7. 通过标准

- [ ] `cmd` 与 `hid` 两条链路可同时保持，互不干扰
- [ ] `getevent -i` 确认为相对鼠标（或明确记录到绝对触控机型）
- [ ] 测得 `pixelsPerHidUnit` 与加速曲线，慢速档线性
- [ ] 归零稳定，落点误差可控且能被线性拟合修正
- [ ] 点击 / 长按 / 滑动 / 滚轮 / 输入 / 系统键全部通过
- [ ] 断链自动释放按键、重连自动归零

P0 通过后，再按 `daemon/PORTING.md` 进入 P1（TCP 监听 + scrcpy 视频源）。
