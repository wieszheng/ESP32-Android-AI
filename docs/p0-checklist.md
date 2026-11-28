# P0 真机验证清单

> **2026-11-28 实测进度**：本机（OPPO Find X7 Ultra / ColorOS 16 / Android 16）已完成 P0-1 / P0-2 / P0-3 / P0-4 全链路、`pixelsPerHidUnit` 程序化标定、P0-6 全部按键与 `wake` 熄屏验证、**P0-7 加密 CLI 全链路（12/12 PASS）**；实测数据、参数与坑见 **[p0-findings.md](p0-findings.md)**；跨 ROM 汇总见 [rom-matrix.csv](rom-matrix.csv)。`wake` 的「零位移报告无效 → `+1/-1` 净零对」修复过程见 [p0-findings.md](p0-findings.md) 的 wake 节与 `docs/p0-6-wake*.json`；P0-7 证据见 `docs/p0-7-cli.json`。剩余 P0-8 断连安全、P0-9 边界确认。

目标：**在写任何 Agent 编排代码之前**，先证明「这块板子能 reliably 把相对鼠标
移动到屏幕上的指定像素」。Android 的 HID 语义与 iOS 不同，这一步不能跳。

准备：
- 刷好固件的 ESP32-WROOM-32E（串口日志正常，已 USB-UART 连电脑）
- 电脑侧可先用**串口调试通道**验证命令 DSL：`pio device monitor` 里敲 `1 ping` / `2 diag` / `3 result 1`，无需手机
- 一台开了「开发者选项 / USB 调试」的 Android 机（建议 Android 10–14 各一台）
- `adb`、Python 3 + `pip install -r requirements.txt`（P0-7 的 `host/cli_client.py` 需要）
- 电脑侧 `scrcpy` 能正常出图（顺带确认 FLAG_SECURE 边界）

---

## P0-1 广播与系统配对

| 步骤 | 预期 |
|---|---|
| 上电，串口 | `ble: advertising as 'ESP32 Agent XXXX'` |
| `nRF Connect` / `bleak` 扫描 | 看到该设备，service 含 `1812` `180F` `...0000` `...0010` |
| Android 设置 → 蓝牙 → 配对 | 弹出配对请求（Just Works），配对成功，显示「蓝牙鼠标/键盘已连接」 |
| 串口 | `ble: central connected`；status 里 `hid` 从 0 → 1 |

**记录**：Android 版本、ROM、是否出现「输入设备」提示。
若配对后立刻断开，见 [wiring-and-flash.md](wiring-and-flash.md) 故障表。

> **Windows 占线（已实测）**：Windows 会把本板接管为系统蓝牙鼠标
> （`Get-PnpDevice -Class Bluetooth` 里出现 `ESP32 Agent XXXX`，串口打印
> `hid: subscribed by conn 0`），此后板子停止广播，Android 搜不到；且 WinRT
> 只向 GATT 客户端暴露 GAP/GATT/DeviceInfo/Battery，`ble-probe.py` 会报
> `Characteristic ...0002 was not found`。**固件侧服务是完整的**（串口
> `ble: svc start plain=1 cli=1` 可证，必要时开 `CONFIG_NIMBLE_CPP_LOG_LEVEL=4`
> 看 `ble_gatts_show_local()` 的完整数据库）。
> 做 Android 验证前：先在 Windows 蓝牙设置里**忘记/移除**该设备，或临时关掉
> 电脑蓝牙，再给板子重新上电；否则 Android 侧扫描不到。
> 本机想发命令请用串口调试通道，或先在系统蓝牙设置里完成配对再试 bleak。

## P0-2 确认 Android 把板子识别成什么设备

```bash
./scripts/p0-probe.sh devices
# 或手工：
adb shell getevent -i
adb shell dumpsys input | grep -A20 -i "ESP32\|Bluetooth"
```

重点看 `getevent -il` 输出里设备的 `BUS` / `PROP` / `ABS` / `REL` 段：

| 期望 | 说明 |
|---|---|
| 有 `REL_X` / `REL_Y` / `REL_WHEEL` | ✅ 相对鼠标，本项目默认路径可行 |
| 有 `ABS_X` / `ABS_Y` 且 `BTN_TOUCH` | ⚠️ 被识别成 Digitizer/触屏，需重新评估（可选切 `0x0D` 描述符档） |
| 完全没有 pointer 类事件 | ❌ HOGP 描述符没被接受，检查 report map / battery service |

同时记录 `adb shell dumpsys input` 里是否有 `Pointer` / `Mouse` 设备，以及
`adb shell settings get system pointer_speed`（若 ROM 暴露）。

## P0-3 归零（home）

```bash
python scripts/ble-probe.py --cmd "1 home"
```

- 观察 scrcpy 画面：鼠标指针应**稳定停在左上角**，不漂移、不触发通知栏。
- 若指针停不住或停在中间：`HOME_REPORTS` / `HOME_UP_REPORTS` 不够，或该 ROM
  对 `-127` 做了截断。加大 `HOME_REPORTS`（`src/config.h`）重测。
- 若向上猛推打开了通知中心 / 快捷设置：减少 `HOME_UP_REPORTS`（上游在 iPad 上
  就遇到这个，从 25 降到 10）。

> 这一步是 Android 与 iOS 差异最大的地方。iOS 需要 AssistiveTouch 才显示指针，
> Android 原生显示指针，归零反而更容易被观察到、也更容易误触边缘手势。

## P0-4 鼠标加速曲线（决定 `pointer.go` 能不能搬）

```bash
python scripts/ble-probe.py --cmd "2 home"
python scripts/ble-probe.py --cmd "3 move 100 0 5"     # 慢速
python scripts/ble-probe.py --cmd "4 home"
python scripts/ble-probe.py --cmd "5 move 100 0 40"    # 快速
```

在 scrcpy 上量两次落点的像素差。

| 结果 | 结论 |
|---|---|
| 两次落点基本一致 | ✅ 无加速或线性，`pointer.go` 的落点线性拟合可直接用 |
| 快速明显更远 | ⚠️ 有加速曲线（本机实测 SPEED=10→k≈2.20、20→3.65、40→5.32）。**已定稿**：固件 `STEP=2`、`pixelsPerHidUnit=2.038`，详见 [calibration.md](calibration.md) |
| 完全不动 / 乱跳 | ❌ 检查 HID report 是否发出（`diag` 命令的 `sent`/`failed`） |

同时跑对角线：

```bash
python scripts/ble-probe.py --cmd "6 home"
python scripts/ble-probe.py --cmd "7 move 100 100"
```

上游 PACE v3 就是为了「对角线与直线距离一致」而做的；如果对角线落点明显
偏短，说明该 ROM 对 X/Y 分别做了 clamp，需要重新校准。

## P0-5 手势与键盘

```bash
python scripts/ble-probe.py --cmd "8 click"
python scripts/ble-probe.py --cmd "9 flick 0 -200"
python scripts/ble-probe.py --cmd "10 type hello world"
python scripts/ble-probe.py --cmd "11 key ctrl+a"
python scripts/ble-probe.py --cmd "12 scroll -3 0"
python scripts/ble-probe.py --cmd "13 reset"
python scripts/ble-probe.py --cmd "14 result 8"     # 应回 "ok 8 ok"
```

- `type` 只支持 ASCII；输入超长会回 `err typed N of M: budget`。
- 每个 reply 都要回显 id；丢 reply 时用 `result` 查，不要重发动作。

## P0-6 Android 专用键（逐台 ROM 验证）

在 **OPPO Find X7 Ultra / ColorOS 16 / Android 16** 上已完成逐键实测（2026-11-28）。
复跑：`python scripts/p0-6-keys.py`；机器可读结果 `docs/p0-6-keys.json`，
按键策略表 `docs/p0-6-key-matrix.csv`，截图 `tools/p0-captures/p0-6-composite.png`。

| 命令 | HID 语义 | Linux `EV_KEY` | 框架层证据 | 实测结果 |
|---|---|---|---|---|
| `homescreen` | Consumer `AC Home` `0x0223` | `KEY_HOMEPAGE` | `KeyEvent scanCode=172` → HOME | ✅ 回桌面 |
| `back` | Consumer `AC Back` `0x0224` | `KEY_BACK` | `KEY_GESTURE_TYPE_BACK` | ✅ 返回上一页 |
| `recents` | Keyboard `Alt+Tab` | `KEY_LEFTALT` + `KEY_TAB` | `KEY_GESTURE_TYPE_RECENT_APPS_SWITCHER` | ✅ 打开最近任务卡片 |
| `volup` | Consumer `0xE9` | `KEY_VOLUMEUP` | `…VOLUME_UP` | ✅ `streamVolume` 60→70 |
| `voldn` | Consumer `0xEA` | `KEY_VOLUMEDOWN` | `…VOLUME_DOWN` | ✅ 70→60 |
| `menu` | Keyboard Application `0x65` | `KEY_COMPOSE`(127) → `Generic.kl key 127 MENU` | 无 | ⚠️ 键已送达，设置首页无菜单，无可见行为 |
| `key esc` | Keyboard `KEY_ESC` | `KEY_ESC` | `KEY_GESTURE_TYPE_CLOSE_ALL_DIALOGS` | ❌ **不是返回键**，不可作 `back` 备选 |
| `wake` | Mouse `REL_X +1/-1` 净零双报告（间隔 20 ms） | `EV_REL REL_X 1` → `-1` | `mWakefulness Dozing→Awake`、`mLastWakeTime` 更新、Display ON | ✅ 熄屏唤醒约 235 ms，见 `docs/p0-6-wake.json` |

**两条判定陷阱**（本次踩到并纠正）：
1. `recents` 打开 Overview 后 `mCurrentFocus` 仍是 `com.android.launcher/...Launcher`，
   与「回桌面」同名；**不能据此判失败**，要看 `dumpsys input` 的
   `KEY_GESTURE_TYPE_RECENT_APPS_SWITCHER` 或截图里的任务卡片。
2. 过滤 `getevent` 的 DOWN 事件要用行尾 `endswith("DOWN")`；
   用 `"DOWN" in line` 会把键名 `KEY_VOLUMEDOWN` 的 UP 行也算进来。

`wake` 熄屏复跑：`python scripts/p0-6-wake.py`（自动熄屏、跑对照、恢复亮屏）；
候选唤醒动作对照：`python scripts/p0-6-wake-alts.py`。机器可读结果
`docs/p0-6-wake.json`（PASS）、`docs/p0-6-wake-before-fix.json`（零位移版 FAIL）、
`docs/p0-6-wake-alts.json`。**零位移报告不能唤醒**：Linux `hid-input` 会丢弃
全零相对报告，必须发 `+1/-1` 净零双报告；`volup` 也不能唤醒。详见
[p0-findings.md](p0-findings.md) 的 wake 节。

**把每台 ROM 的结果写进 `docs/p0-6-key-matrix.csv`**（按键策略表，电脑侧 Agent 按此生成
按键策略），ROM 级参数写进 `docs/rom-matrix.csv`。

## P0-7 加密 CLI 链路 ✅ 已完成

2026-11-28 在板子 + Windows 上跑通，**12/12 判据 PASS**，机器可读结果
`docs/p0-7-cli.json`。本机没有 Go 工具链，因此用 Python 复刻上游 `esp32agent`
的 `cli/internal/proto`（`host/cli_client.py`），并先用上游黄金向量
`docs/upstream-cli-vectors.json` 做 20 项字节级断言（20/20 PASS），证明客户端
与上游 Go CLI、固件 `src/portable/cli_proto.c` 完全兼容。

```bash
pip install bleak cryptography
python -m host.cli_client --vectors docs/upstream-cli-vectors.json
python scripts/p0-7-cli.py            # 自动复位重开 3 分钟配对窗口
```

脚本自动完成：复位 → `unpair-cli` 清 CLI 配对（**bond 保留，Android 自动重连**）→
扫描 → PAIR → HELLO → 6 条加密命令 → 断开 BLE → **全新进程重连、只 HELLO 不
PAIR** → 发命令 → 串口取证。

| 判据 | 实测 |
|---|---|
| PAIR / PAIRED + PairMAC | ✅ `board id 180046DF948C` 与启动日志一致 |
| HELLO / WELCOME + HelloMAC | ✅ 两次 `cli: session up` |
| 加密命令 | ✅ `1 ping`→`1 ok`、`2 info`→`2 ok {…}`、`3 pace`→`ok 3`、`4 diag`→`ok {…}`、`5 result 1`→`ok 1 ok`、`6 status`→`ok`；串口显示来源是 `cmd[c]` 而不是明文的 `cmd[a]` |
| `status` 流 | ✅ `'s'` JSON 里 `cli=1`、`pair` 162→160 递减、heap 216008→215880 |
| 未知客户端 | ✅ 未配对 `client_id` 发 HELLO → `0xE0 not paired` |
| 断线重连 | ✅ `ble: central disconnected (0 peer(s))` 后重连，`pair_called=false`，`7 ping`→`7 ok`，**没有重新 PAIR** |

> **固件改动（必需）**：`src/ble_link.cpp` 的 `onConnect` 现在在连接数未满时重新
> `startAdvertising()`。NimBLE 默认连接后停止广播，导致手机占着 HOGP 链路时
> 电脑侧 CLI 根本连不上 `...0010`；产品架构本来就要求两个 central 并存。
>
> CLI 的 `stream` / `snap` / `net` 等视频与 Wi-Fi 子命令在本项目上不支持
> （眼睛在 scrcpy），HID 与命令通道完全可用。见 README「与电脑侧项目的对接」。

## P0-8 断连安全 —— 源码已实现，编译通过，**待烧录真机复验**

| 操作 | 预期 |
|---|---|
| 执行 `press` 后关掉板子电源 / 关手机蓝牙 | 手机不应残留「一直按住」状态 |
| 重新连上后发 `reset` | 立即释放，可安全重试 |
| 发 `press_for 30000` 后不理会 | 30 s 后自动松开（不会永久按住） |
| **电脑侧 worker 反复断连 / 重连（daemon 不重启）** | **Android HOGP 仍在线，后续 HID 报告不报 `Bluetooth HID report failed`** ← 本轮修复的核心缺口 |
| 断连瞬间有命令在队列里 | 该命令被丢弃（`command_on_disconnect()` + link generation），新链路上不会执行旧命令；host 同样不 replay |

实现：`ble_link.cpp::onDisconnect(srv, NimBLEConnInfo&, int reason)` 按
`connInfo.getConnHandle()` 区分中心设备；
`ble_hid.cpp` 用 `hidPeers[]` 逐连接记录三个输入报告的 CCCD 订阅；
`command.cpp` 断连时清空队列、取消 `holdUntil`、递增 `linkGeneration`。
离线守卫 `scripts/p0-89-probe.py` **81/81**（含 2.x 迁移守卫），`python -m platformio run`
**SUCCESS**（espressif32 8.0.0 / NimBLE 2.6.0 / GCC 14.2，RAM 12.4% / Flash 50.4%，
`-Wall` 零警告）。**尚未 `upload`**：烧录会硬复位打断 Android 蓝牙，且跨 IDF 大版本可能需重新配对。

## P0-9 边界确认 —— 源码已实现，编译通过，**待烧录真机复验**

- 打开一个银行 App / 支付页 / DRM 视频，看 scrcpy 是否黑屏 → 记录哪些 App 触发 FLAG_SECURE。
- 打开游戏 / 金融类 App，确认 BLE HID 输入被当作真实外设（不被判为注入）。
- 连续跑 100 次 `home + move + click`，记录 `diag` 的 `failed` 与 status 的 `heap` 是否单调下降（内存泄漏）。
- **已加固的固件边界**：命令行拒绝控制字符 / ≥256 B；数值参数严格 `strtol`
  （旧 `toInt()` 静默把 `abc` 变 0）；`move`/`flick` DX/DY 绝对值 ≤ 4096、
  报告数 ≤ 1200（旧 `pace.c` 对 `move 2000000000 0` 会无预算卡死 `loop()`）；
  `scroll` −127…127、`press_for` 1–60000、`result` 0…2147483647；
  `cli_session.cpp::plain()` 的栈缓冲显式截断到 `CLI_PLAIN_CAP=96`。
- **电脑侧同源校验**：`host/validate.py` 拒绝 NaN/Inf、控制字符、命令注入、
  超长文本、非法 intent step、密钥/验证码；`scripts/p1b-probe.py` **73/73**。

---

## 通过标准

进 P1 前必须满足：

1. P0-1 / P0-2 通过：被识别为相对鼠标，能稳定配对。
2. P0-3 归零可重复，落点偏差 < 5 px。
3. P0-4 ✅ **已完成**：`STEP=2`、`pixelsPerHidUnit=2.038`、`Span{530,1166}`、R²=0.999986，详见 [calibration.md](calibration.md)。
4. P0-6 ✅ **已完成**：`back` / `recents` / `volup` / `voldn` / `homescreen` / `wake`（熄屏）全部 PASS，详见 [p0-findings.md](p0-findings.md) 与 `docs/p0-6-key-matrix.csv`。
5. P0-7 ✅ **已完成**：PAIR/HELLO/DATA 全链路、6 条加密命令、`status`/防重放、断连重连只 HELLO、未知客户端被拒，12/12 判据 PASS。详见 [p0-findings.md](p0-findings.md) 的 P0-7 节与 `docs/p0-7-cli.json`。
6. `heap` 稳定 > 150 KB，`diag.failed` 在 100 次动作中为 0（或可解释）。

任何一项不通过，先改固件 / 常量，不要往上叠 Agent 逻辑。
