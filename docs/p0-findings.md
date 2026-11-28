# P0 真机实测记录

实测时间 2026-11-28。目标：证明「ESP32-WROOM-32E 作为 BLE HID 相对鼠标」能被 Android 正确识别并可靠驱动，为电脑侧指针换算提供参数。

> **实现说明**：本文写于「移植上游 Go daemon」阶段，文中的 `pointer.go` 指上游
> Go 口径。当前工程电脑侧为**纯 Python**，实际落在 `host/pointer.py` +
> `host/config.py`；所有实测数值与结论不变。

## 环境

| 项 | 值 |
|---|---|
| 板子 | ESP32-WROOM-32E (ESP32-D0WD-V3 rev3.1)，fw 0.1.0，COM7 / CP210x |
| 手机 | OPPO Find X7 Ultra，model `PHY110` |
| 系统 | Android 16 (SDK 36)，`PHY110_16.0.10.500(CN01)` / ColorOS |
| 屏幕 | 物理 1440×3168，逻辑（Override）**1080×2376**，密度 640 → 480 |
| 指针设置 | `pointer_speed=0`，`pointer_location=1`（已开「指针位置」叠加层） |
| adb | Android Debug Bridge 1.0.41 / 37.0.3，装在 `tools/platform-tools/` 并加入用户 PATH |
| scrcpy | 5.0.1（winget，命令别名 `scrcpy`） |

## P0-1 配对 ✅

Android 系统蓝牙里能看到 `ESP32 Agent 948C` 并配对成功。串口出现 `ble: central connected`。配对前必须先在 **Windows 蓝牙设置里忘记该设备**（见下方「坑 2」），否则板子被 Windows 占着不广播。

## P0-2 设备类型 ✅ 决定性结论

`getevent -il` 显示板子被识别为**两个独立的蓝牙输入设备**：

```
event13  name: "ESP32 Agent 948C Mouse"      bus=0005 vendor=303a product=1001
  KEY: BTN_MOUSE BTN_RIGHT BTN_MIDDLE BTN_SIDE BTN_EXTRA
  REL: REL_X REL_Y REL_HWHEEL REL_WHEEL REL_WHEEL_HI_RES REL_HWHEEL_HI_RES
  input props: <none>
event14  name: "ESP32 Agent 948C Keyboard"   bus=0005 vendor=303a product=1001
```

`dumpsys input`：
```
Device 12: ESP32 Agent 948C Mouse
  Sources: KEYBOARD | DPAD | MOUSE | JOYSTICK
  X: source=MOUSE, min=0.000, max=1079.000
  Y: source=MOUSE, min=0.000, max=2375.000
  Mode: POINTER
  PointerVelocityControlParameters: scale=1.000, lowThreshold=500.000,
                                    highThreshold=3000.000, acceleration=3.000
```

**结论**：`REL_X/REL_Y` 齐全、无 `ABS_X/ABS_Y`、无 `BTN_TOUCH`、无 `INPUT_PROP_DIRECT` —— 是标准**相对鼠标**，正是本项目默认路径。`abs_mouse.h` / Digitizer `0x0D` 不需要。坐标上限 1079×2375 与逻辑分辨率一致，即指针工作在 1080×2376 空间。

⚠️ 但 **`acceleration=3.0` 说明这台机器有鼠标加速曲线**，快速移动会被框架层放大。这是 P0-4 的核心约束。

## P0-3 归零与报告链路 ✅

- `home` = 25 × `REL_X(-127)` + 10 × `REL_Y(-127)` = **35 个 HID 报告**（`0xffffff81` = -127，two's complement）。
- Android 侧 `adb shell getevent -l /dev/input/event13` 实测抓到 `EV_REL REL_X ffffff81`，**HID 报告确实到达内核**并被解析为相对位移。
- `diag` 返回 `{"sent":N,"failed":0,"maxMs":0}`，板子侧 notify 无失败。

## P0-4 SPEED 语义与加速发生的位置（新发现）

| 命令 | HID 报告数 | 内核收到的 `REL_X` |
|---|---|---|
| `home` | 35 | `ffffff81` (-127) |
| `move 100 0 5` | 20 | `00000005` (=5) |
| `move 100 0 40` | 3 | 40 / 40 / 20 |

`sent` 累计 90 → 128，与 `35×4 + 20 + 3` 完全吻合，说明 **SPEED 就是「每个报告的 HID 位移单位」**，总位移恒定、报告数由 SPEED 决定。

**关键结论**：HID 单位 → Linux 内核 `EV_REL` 是 **1:1 传递**，内核层没有缩放；加速发生在 Android 框架层 `PointerVelocityControl`（`acceleration=3.0`）。因此：

1. 电脑侧必须**固定低 SPEED（实测 `STEP=2`）**，让 velocity = SPEED / `STEP_MS` 低于
   `lowThreshold=500`，保持 `scale=1.0`。SPEED=10 就有约 28 px 起步偏置，≥20 严重放大。
2. `pixelsPerHidUnit` **已程序化标定完成**：`d = 2.03973·N − 0.877 px`，详见
   [calibration.md](calibration.md)。
3. 固件默认 `STEP` 已由 10 改为 2，上游 `move %d 0`（不带 SPEED）自动走线性区，Go 侧无需改动。

## P0-4 标定：坐标其实是程序可读的 ✅

**上一版这里写「只能目视标定」是错误结论**，原因是当时 grep 的关键词没覆盖
`hoveringPointers` 字段。实际 `dumpsys input` 在 Gesture Monitor 的 `mDeviceStates`
里记录了**实时鼠标指针坐标**：

```
hoveringPointers=[Pointer(id=0, MOUSE) at (438.158, 0)]
```

`home` → `(0.0, 0.0)`，`move 200 0 10` → `(438.158, 0.0)`，再 `home` → `(0.0, 0.0)`；
10 个 monitor 上报同一坐标，精度 0.001 px。与 SurfaceFlinger 的 `Sprite#546`
（72×72 光标图层）相互印证。

反向对照（这些确实不行）：
- `screencap -p` **不捕获系统 PointerController 光标层**，三张截图画面完全一致。
- 开发者选项「指针位置」叠加层只显示**触摸**的 `dX/dY/Xv/Yv`，鼠标不更新它（全为 0.0）。
- `dumpsys input` 的 `MouseCursorController` 段只有 viewport / icon 状态；
  `Recent events` 里没有 `source=MOUSE` 的 MotionEvent。

**定稿参数**（`scripts/calibrate.py` + `scripts/calibrate-focus.py`，原始数据
`docs/calibration-*.csv`）：

| 项 | 值 |
|---|---|
| 工作点 | `STEP=2` / `STEP_MS=8`（velocity 250 单位/s） |
| 映射 | `d = 2.03973 × N − 0.877 px`，R² = **0.999986** |
| `pixelsPerHidUnit` | **2.038** |
| 重复性 | k = 2.03803 ± 0.00491（N=200，n=3） |
| 回程 | `0 → 408.3 (+200) → 204.2 (−100)`，误差 **0.0 px** |
| `pointer.go` Span | `{W:530, H:1166}` |
| SPEED=10 对照 | k 2.12~2.89、约 28 px 起步偏置，**不可用** |
| SPEED≥20 对照 | k 3.65~5.32（加速 / clamp），**不可用** |

目视请看**手机屏幕上的白色箭头光标**本身；数值以 `dumpsys` 为准。
叠加层截图存档在 `tools/p0-captures/calibration-visual.png`（可见触摸叠加层全为 0.0，
正好佐证鼠标不更新它）。

## 三个必须知道的坑

**坑 1 — 打开串口会复位板子（已修）**
CP210x DevKit 把 DTR→IO0 / RTS→EN 接线用于自动下载。`pyserial` 或 `pio device monitor` 打开 COM7 时电平跳变会触发 EN 复位 → 板子重启、Android BLE 断开、HID 尚未订阅 → 紧接着发命令得到 `err Bluetooth HID report failed`（本次实测踩到）。

修法：
- Python：先构造对象、在 `open()` **之前** 设 `s.dtr = False; s.rts = False`（已验证：打开后 2.5 s 无启动横幅，板子保持运行）。
- PlatformIO：`platformio.ini` 已加 `monitor_dtr = 0` / `monitor_rts = 0`（不影响 `pio run -t upload`，esptool 有自己的 DTR/RTS 序列）。
- 调试会话**保持串口只打开一次**；若确实复位了，先等串口出现 `hid: subscribed` 再发动作。

**坑 2 — Windows 占线（已实测）**
Windows 会把 HOGP 设备接管为系统蓝牙鼠标，板子停止广播、Android 搜不到；且 WinRT 只给 GATT 客户端暴露 GAP/GATT/DeviceInfo/Battery，`ble-probe.py` 报 `...0002 not found`。固件侧 GATT 是完整的（`ble: svc start plain=1 cli=1`）。做 Android 验证前先在 Windows 蓝牙设置里**忘记该设备**或关掉电脑蓝牙。

**坑 3 — 链路刚重连时别发大位移命令**
`move 0 1800 10` 会拆成大量报告，在 Android 刚重连、尚未订阅 HID 时必然失败。先 `home` 探活（reply 为 `ok`）再发动作。

## 给电脑侧的参数建议

| 参数 | 建议值 | 依据 |
|---|---|---|
| 坐标空间 | 1080 × 2376（逻辑） | `wm size` Override / `Device 12` X,Y 上限 |
| 手势 SPEED | **固定 2**（固件 `STEP=2` / `STEP_MS=8`） | velocity 250 单位/s < `lowThreshold=500`，scale=1.0 |
| `pixelsPerHidUnit` | **2.038**（`d = 2.03973·N − 0.877px`） | [calibration.md](calibration.md)，R²=0.999986 |
| `pointer.go` `Span` | `{W:530, H:1166}` | 1080/2.038、2376/2.038 |
| `Calibrate()` | **必须跳过**，改为注入预设 Span | screencap 抓不到光标层，`findPointer()` 必然失败 |
| 归零报告数 | 35（25 X + 10 Y） | 实测 `home` |
| 断链恢复 | 等 `hid: subscribed` 再发 | 坑 1 |

通过标准见 [p0-checklist.md](p0-checklist.md)；跨 ROM 结果汇总见 [rom-matrix.csv](rom-matrix.csv)。

## P0-6 逐键验证（back / recents / volup）

2026-11-28 在 OPPO Find X7 Ultra / ColorOS 16 / Android 16 上完成。可复跑脚本
`scripts/p0-6-keys.py`，机器可读结果 `docs/p0-6-keys.json`，按键策略表
`docs/p0-6-key-matrix.csv`，截图 `tools/p0-captures/p0-6-composite.png`。

**三层取证**（避免只靠目视）：
1. 内核层 `getevent -l` → `EV_KEY` 键名，全部来自 `/dev/input/event14`（蓝牙键盘）；
2. 框架层 `dumpsys audio` 的 `STREAM_MUSIC streamVolume` 与 `dumpsys input` 的
   `KeyGestureEvent` / `RecentQueue`；
3. UI 层 `screencap` 截图存档。

| 命令 | 内核 EV_KEY | 框架层 | 结论 |
|---|---|---|---|
| `volup` | `KEY_VOLUMEUP` | `streamVolume 60→70`、`KEY_GESTURE_TYPE_VOLUME_UP` | ✅ |
| `voldn` | `KEY_VOLUMEDOWN` | `70→60`、`…VOLUME_DOWN` | ✅ |
| `back` | `KEY_BACK` | `KEY_GESTURE_TYPE_BACK`，Settings→Launcher | ✅ |
| `recents` | `KEY_LEFTALT` + `KEY_TAB` | `KEY_GESTURE_TYPE_RECENT_APPS_SWITCHER`，截图为任务卡片 | ✅ |
| `homescreen` | `KEY_HOMEPAGE` | `KeyEvent scanCode=172` → HOME | ✅ |
| `menu` | `KEY_COMPOSE`(127) | `Generic.kl key 127 MENU`；设置首页无菜单 | ⚠️ 键已送达，无可见行为 |
| `key esc` | `KEY_ESC` | `KEY_GESTURE_TYPE_CLOSE_ALL_DIALOGS` | ❌ 不是返回键 |
| `wake` | `EV_REL REL_X 1` → `-1`（净零） | `mWakefulness Dozing→Awake`、`mLastWakeTime` 更新、Display ON | ✅ 熄屏唤醒（修复后） |

**两个纠正过的误判**：
- 初版用 `mCurrentFocus` 判 `recents`，看到「Settings→Launcher」以为 Alt+Tab 只是回桌面。
  实际 Overview 窗口归属 Launcher，截图明确显示任务卡片 + 「清除」按钮；
  `dumpsys input` 里 `keycodes=[61], modifierState=2 → KEY_GESTURE_TYPE_RECENT_APPS_SWITCHER`
  是铁证。**focus 不能作为 recents 的判据**。
- 过滤 `getevent` 的 DOWN 行用了 `"DOWN" in line`，把 `KEY_VOLUMEDOWN ... UP` 也算进来；
  改为 `line.strip().endswith("DOWN")`。

**给电脑侧 Agent 的按键策略**：返回只用 `back`，最近任务只用 `recents`，
**不要用 `key esc` / `key back` / `menu` 替代**。`Generic.kl` 里
`key 127 MENU` / `key 139 MENU` / `key 158 BACK` / `key 172 HOME` / `key 580 APP_SWITCH`
说明 Android 认的是 Linux scanCode，不是 HID usage 名。

## P0-6 wake 熄屏验证（2026-11-28，本轮完成）

复跑：`python scripts/p0-6-wake.py`（自动熄屏 → 静置对照 → `getevent` 监听 →
发 `wake` → 框架层轮询 → 截图，结束把屏幕恢复成亮屏）；候选探测
`python scripts/p0-6-wake-alts.py`。

| 证据层 | 修复前（零位移报告） | 修复后（`+1/-1` 净零对） |
|---|---|---|
| 板子 | `diag.sent +1`、`failed=0`、reply `ok` | `sent +2`、`failed=0`、reply `ok` |
| 内核 `getevent -l` | **0 条 `EV_REL`**（全零被 hid-input 丢弃） | `EV_REL REL_X 00000001` + `EV_SYN`，随后 `EV_REL REL_X ffffffff` + `EV_SYN` |
| 框架 | `mWakefulness=Dozing`、`Display State=DOZE_SUSPEND→OFF`、`mLastWakeTime` 不变 | `Dozing→Awake`、Display ON、`mLastWakeTime` 8415861→8569903，延迟 **235 ms** |
| UI | 截图亮度 7.2（AOD）→ 0.0（全黑） | 6.99（AOD）→ 80.02（锁屏） |
| 判定 | **FAIL** | **PASS** |

**根因**：Linux `hid-input` 对相对轴值为 0 的报告不产生 `input_report_rel` /
`input_sync`，所以 Android `InputReader` 收不到任何事件，
`PhoneWindowManager` 的非交互态 `wakeUp` 分支不会被触发。BLE 链路在熄屏时
是完好的（`sent` 正常增加、`dumpsys input` 里 ESP32 Mouse/Keyboard 设备仍在），
**不是断连问题**；`dumpsys power` 显示熄屏态是 `Dozing`（AOD → `OFF`），
不是 `Asleep`，判据用 `mWakefulness != Awake` + `mLastWakeTime` 增量。

**对照设计**（排除假阳性）：熄屏后静置 3 s 不发任何 HID 命令、启动 `getevent`
监听再等 1 s、拍熄屏截图，三次采样全部保持 `Dozing`；只有 `wake` 发出之后
才出现 `Awake`。`volup` 作阴性对照：键确实到达内核（`KEY_VOLUMEUP DOWN/UP`），
但屏幕不亮、音量 60→60 未变（AOSP 音量键不是 wake key）。

**候选唤醒动作**（`docs/p0-6-wake-alts.json`，8 个）：`move 1 0`、`scroll 1 0`、
`click`、`key space`、`key esc`、`back`、`homescreen` 全部 PASS，`volup` FAIL。
选 `move +1/-1` 而非按键，因为它是唯一净零位移、不点击、不导航、不改音量的方案。

**固件改动**：`src/command.cpp` 的 `wake` 由 `hid_mouse_move(0,0)` 改为
`hid_mouse_move(1,0); delay(WAKE_GAP_MS); hid_mouse_move(-1,0);`，
`src/config.h` 新增 `WAKE_GAP_MS 20`。`pio run` / `pio run -t upload` 均通过
（RAM 12.3% / Flash 50.2%）；烧录后 Android 自动重连 HOGP，探活 `home` 第 2 次即 `ok`。

> **测试脚本的一个坑**：初版用后台线程读串口，在熄屏 BLE sniff 期间会丢 reply
> （`reply=None`），误判成 `LINK_LOST_BUT_AWOKE`。改成 `p0-6-keys.py` 同款的
> 同步轮询 `read()` 后拿到干净 `3 ok`。板子侧 `diag sent +2 / failed 0` 与
> `getevent` 的 `+1/-1` 是独立于 reply 的兜底证据。

**给电脑侧 Agent 的唤醒策略**：截图全黑 / AOD 时先发一次 `wake`，等 300 ms
再取帧；**不要用 `volup` 或任何音量键唤醒**，也不要用 `click` / `homescreen`
代替（会点击或回桌面）。

机器可读结果：`docs/p0-6-wake-before-fix.json`（FAIL）、
`docs/p0-6-wake.json`（PASS）、`docs/p0-6-wake-alts.json`（8 个候选）。

---

## P0-7 加密 CLI 链路 ✅（12/12 PASS）

目标见 [p0-checklist.md](p0-checklist.md)：`...0010` 服务能完成 PAIR → HELLO →
DATA 发命令，且**断开 BLE 重连后只 HELLO、不重新 PAIR**。机器可读结果
`docs/p0-7-cli.json`。

### 验证路径（本机没有 Go 工具链）

上游 Go CLI 的 `cli/internal/proto/{crypto,session}.go` 是协议权威实现，还自带
`cli/testdata/vectors.json`（已复制为 `docs/upstream-cli-vectors.json`）。host 也
没有 gcc/mbedTLS，无法把 `src/portable/cli_proto.c` 编成 host 程序对拍，于是走
「黄金向量 → Python 客户端 → 真机」三级证据链：

1. `host/cli_client.py` 用 `cryptography` 复刻上游 proto（X25519 →
   HKDF-SHA256 → AES-128-GCM **12 字节 tag**，AAD = `[type][ctr u32 LE]`，
   nonce = `stream || 7×0 || ctr LE`）。`--vectors` 跑 **20/20 断言全过**：
   `c_pub` / `b_pub` / `shared` / `K` / `pair_mac` / `hello_mac` / `k_c2b` /
   `k_b2c`，以及 C/B/V 三条流的 seal/open 与「错误 stream 必须拒绝」。
   这一步证明 Python 客户端与上游 `esp32agent` 字节级一致。
2. `scripts/p0-7-cli.py` 用该客户端连真板，PAIR/HELLO/DATA 全部成功 →
   反证固件 `cli_proto.c` 与上游兼容。

### 坑 4：Windows 占着 HOGP 连接时 `...0010` 不可达

之前 P0-1 记过「WinRT 只暴露 GAP/GATT/DeviceInfo/Battery 的缓存 GATT」。本次
复位后串口日志给出更精确的因果：

```
ble: advertising as 'ESP32 Agent 948C'
ble: central connected            <- 立刻被某个 central（手机/Windows）接管
hid: subscribed by conn 0
```

NimBLE **连接后默认停止广播**，而 `onConnect` 没有重启广播，于是板子在
`bleak` 扫描里彻底消失，`...0010` 无从连接。这不只是测试障碍：产品架构本来就
要求「Android 走 HOGP + 电脑走 CLI」两个 central 并存。

**修复**：`src/ble_link.cpp` 的 `ServerCb::onConnect` 在
`peers < CONFIG_BT_NIMBLE_MAX_CONNECTIONS` 时重新 `startAdvertising()`，并给
日志加上 peer 数。烧录后（因删除守卫改用 `PLATFORMIO_BUILD_DIR=.pio/build-p07`
全新编译）板子自由广播，`bleak` 连上后能列出完整服务：

```
SVC 6e400001-...-0000   0001(write,write-nr) 0002(notify) 0003(notify,read)
SVC 6e400001-...-0010   0011(write) 0013(write-nr) 0012(notify)
```

> 广播数据里只放得下 1812 / 180f / 0000 三个 UUID（31 字节限制），`0010`
> 靠连接后的服务发现拿到，与上游一致。

### 实测数据

| 项 | 结果 |
|---|---|
| 设备 | `8C:94:DF:46:00:1A` / `ESP32 Agent 948C`，board id `180046DF948C`（与启动日志一致） |
| PAIR / PAIRED | `PairMAC` 校验通过，串口 `cli: paired a new client (1 total)` |
| HELLO / WELCOME | `HelloMAC` 校验通过，首次 DATA 触发 `cli: session up` |
| 6 条加密命令 | `1 ping`→`1 ok`、`2 info`→`2 ok {"fw":"0.1.0",...}`、`3 pace`→`3 ok 3`、`4 diag`→`4 ok {...}`、`5 result 1`→`5 ok 1 ok`、`6 status`→`6 ok` |
| 来源区分 | 串口日志是 `cmd[c]`，不是明文通道的 `cmd[a]` |
| `'s'` status 流 | `cli=1`、`pair` 162→160 递减、heap 216008→215880 |
| 未知客户端 | 未配对 `client_id` 发 HELLO → `0xE0 not paired` |
| 断线重连 | `ble: central disconnected (0 peer(s))` → 重连 → `pair_called=false` → `7 ping`→`7 ok`，第二次 `cli: session up` |

12 条判据（含 20/20 向量、board id 交叉验证、两次 session up、断连日志）全部 PASS。

### 坑 5：两个测试脚本自身的 bug（不是固件问题）

- `Link.recv()` 沿上游 Go 的语义对非 DATA 帧剥掉首字节 type；但 DATA 帧的
  type 字节是 **GCM AAD 的一部分**，必须保留。首轮 6 条命令全报 `InvalidTag`，
  独立诊断脚本直接读原始帧却能正常解出 `b'r1 ok'`。修法：`recv(..., strip_type=False)`
  用于 DATA。
- 串口 `cmd()` 会自动补 `<id>`，调用时却传了 `"1 unpair"`，实际发出
  `1 1 unpair`，板子把 `1` 当命令名回 `err unknown command: 1`。实验里
  `cmd[a] 1 1 ping => ...` 实锤。修法：只传裸命令 `cmd("unpair")`。
- WinRT 在**同一进程**里断开再连同一设备，`GetGattServicesAsync` /
  `start_notify` 会抛 `ERROR_OPERATION_ABORTED`（`BleakError: disconnected`）。
  修法：重连阶段放到**全新 Python 进程**（`--phase2`，K / client_id 只经 stdin
  传递、不落盘），WinRT 蓝牙栈重新初始化后重连稳定通过。

> 配对窗口（开机 180 s）只约束 PAIR，不约束 HELLO，所以窗口关闭后重连依然可用；
> NVS 里保留的配对在下一次启动日志里显示为 `cli: 1 paired client(s)`，进一步
> 证明配对确实持久化。
