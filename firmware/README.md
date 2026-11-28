# firmware — ESP32-WROOM-32E BLE HID

**ESP32-WROOM-32E 上的 BLE HID 桥接固件** —— 把一块经典 ESP32 变成 Android 的蓝牙鼠标 + 键盘；电脑侧 `host/`（Python）当脑，scrcpy 取帧当眼。

PlatformIO + Arduino，零 PSRAM、零 Wi-Fi 视频、零 AirPlay。

> 派生自 [onehumanbeing/esp32-iphone-agent](https://github.com/onehumanbeing/esp32-iphone-agent)
> （MIT, **Copyright (c) 2026 Henry Yuan**）。上游移植代码在 `src/portable/`，
> 署名与许可证见 [LICENSE.upstream](LICENSE.upstream)、[NOTICE.upstream](NOTICE.upstream)。
>
> **路径约定**：`docs/` / `scripts/` / `tools/` 均指**项目根**下的统一目录；本文档位于
> `firmware/`，所以 Markdown 链接写作 `../docs/...`。命令示例默认在项目根执行，
> `pio` 命令需先 `cd firmware`。

---

## 为什么不是直接改用上游固件

| | 上游 XIAO ESP32-S3 | 本项目 ESP32-WROOM-32E |
|---|---|---|
| USB | ✅ 原生 USB OTG，可做 USB HID | ❌ **无 USB OTG**，只能 BLE HID |
| BLE | 5.0 | 4.2（HOGP 足够） |
| 内存 | 512 KB + **8 MB PSRAM** | **520 KB SRAM，无 PSRAM** |
| 视频 | 板子跑 AirPlay receiver，转发 H.264 | ❌ 不转发，眼睛在电脑侧（scrcpy） |
| 大脑 | iPhone 上的 Swift App | ❌ 不跑，电脑侧 Agent |

上游固件的复杂度几乎全在「板子当眼睛」：`wifi_video.cpp` / `video_link.cpp` / UxPlay / RTSP / FairPlay / H.264 GOP 缓冲 / UDP 重传，这些都要 PSRAM 和高吞吐 Wi-Fi。既然脑和眼都在电脑侧，**板子只剩两件事**：HOGP 输入 + 加密命令通道。6000 行上游固件收敛成本项目约 1200 行。

上游的 USB 绝对鼠标 `abs_mouse.h`（0–32767）在 WROOM-32E 上物理不存在；且 Android 会把 Generic Desktop 下的绝对 X/Y 当相对位移处理。因此本项目**只实现相对鼠标 + 归零校准**，与电脑侧落点拟合配套。

## 依赖版本（2026-11-28 升级到最新）

| 组件 | 版本 |
|---|---|
| PlatformIO `espressif32` | **8.0.0**（`platform = espressif32@^8.0.0`） |
| Arduino-ESP32 core | **3.3.12**（`framework-arduinoespressif32 @ 4.30312.261116`） |
| ESP-IDF | **5.5.x** |
| 编译工具链 | **xtensa-esp-elf GCC 14.2.0**（旧 GCC 8.4 不再使用） |
| NimBLE-Arduino | **2.6.0**（`h2zero/NimBLE-Arduino@^2.6.0`） |

升级前是 `espressif32 6.13.0` / core 2.0.17 / IDF 4.4 / GCC 8.4 / NimBLE 1.4.3。
两者必须**一起升**：NimBLE 2.x 要求 Arduino core 3.x / IDF 5.x。1.x → 2.x 是
**破坏性 API 变更**（连接回调改 `NimBLEConnInfo&` 且 `onDisconnect` 多一个
`reason`、HID setter 改名、断连后不再自动重启广播、`setCallbacks` 默认会
`delete` 回调对象），本工程源码已按 2.6.0 真实头文件逐项适配，清单见
`../docs/PORTING.md`。

> **烧录风险**：跨 IDF 4.4 → 5.5 / core 2 → 3 大版本，NVS 里的 BLE bond /
> 配对记录格式可能变化，**首次烧录后 Android 可能需要在蓝牙设置里重新配对**；
> 且烧录必然硬复位、打断现有 Android HOGP 链路。按既定选择本轮只编译不烧录。

## 架构

```
┌─ 电脑侧 host/（Python MCP server / 任意 AI Agent）──────────────────┐
│  scrcpy ── H.264 ──> screenshot ──> 视觉模型 ──> 动作 DSL           │
│  host/cli_client.py ──> "<id> <command>"（...0010 加密通道）         │
└─────────────────────────── BLE ─────────────────────────────────────┘
                                 │
                ┌────────────────▼─────────────────┐
                │  ESP32-WROOM-32E                 │
                │  · NimBLE HOGP (0x1812)          │  ← 系统蓝牙配对
                │  · 0000 cmd/reply/status (明文)  │  ← 调试 / 自写客户端
                │  · 0010 cli_in/cli_out (加密)    │  ← 应用层 X25519+AES-GCM
                │  · 命令 DSL → HID report         │
                └────────────────┬─────────────────┘
                                 │ Bluetooth HID
                          ┌──────▼──────┐
                          │   Android   │
                          └─────────────┘
```

**两条 BLE 链路职责分离**：HID 通道必须走 Android 系统蓝牙配对（HOGP 要求加密）；CLI 命令通道刻意**不做 OS 配对**，用应用层加密（避免 macOS/Windows 的 stale bond 问题，与上游一致）。

## 快速开始

```bash
# 在项目根执行
pip install -r requirements.txt
adb devices
scrcpy                      # 目视标定鼠标指针用

cd firmware                 # 以下命令都在 firmware/ 下执行
# 1. 接线 / 供电（见 ../docs/wiring-and-flash.md）
pio run
pio run -t upload
pio device monitor          # 115200 8N1
```

串口应打印：

```
=== esp32-wroom32e fw 0.1.0 ===
heap at boot: 234568 bytes, no PSRAM (classic ESP32)
hid: HOGP ready, report map 167 bytes
ble: advertising as 'ESP32 Agent A1B2'
ready as 'ESP32 Agent A1B2', heap=198764
```

**串口调试通道**（`DEBUG_SERIAL=1`，默认开启）：在 `pio device monitor` 里直接输入同样的 `<id> <command>` 行即可驱动 HID，回复会回显到串口。Windows 会把 HOGP 设备接管为系统蓝牙鼠标、对 GATT 客户端隐藏 `...0000` 服务，此时用串口通道就能在电脑上先验证命令 DSL 与 HID 报告：

```
1 ping            -> ok
2 diag            -> 2 ok {"sent":0,"failed":0,"maxMs":0}
3 result 1        -> 3 ok 1 ok
```

`move` / `click` 会真的移动并点击**电脑**的鼠标指针，试之前先存好手头工作；正式手势验证请到 Android 上做。

> **打开串口会复位板子**：CP210x DevKit 的 DTR/RTS 接在 IO0/EN 上。`platformio.ini` 已设 `monitor_dtr = 0` / `monitor_rts = 0`；自写 Python 脚本要在 `open()` **之前**设 `s.dtr = False; s.rts = False`，且整个调试会话只开一次串口，否则板子重启、Android BLE 断开，命令会报 `err Bluetooth HID report failed`。详见 [../docs/p0-findings.md](../docs/p0-findings.md)。

然后按 [../docs/p0-checklist.md](../docs/p0-checklist.md) 做真机验证：Android 配对 → `getevent -i` 确认设备类型 → 归零与鼠标加速曲线实测 → 加密 CLI 连通。**P0-1…P0-7 已全部实测通过**（P0-7 为 12/12 PASS，见 `../docs/p0-7-cli.json`）。**P0-8 断连安全 / P0-9 边界确认已烧录并真机验证通过**（2026-11-28 `erase + upload`、四段 Hash verified；Android 重新配对后 HID 与双 central `peers: 2` 稳定）；`unpair` 已拆分为 `unpair-cli`（只清 CLI 配对、保留 Android HOGP bond）与全清 `unpair`。离线守卫见 `scripts/p0-89-probe.py`（**81/81**）。

## 命令速查

命令是纯文本行 `<十进制id> <command>`，回复 `<id> ok` / `<id> err <原因>`，**与上游 `../docs/upstream-ble-protocol.md` 逐字兼容**：

| 命令 | 说明 |
|---|---|
| `ping` / `pace` / `info` / `heap` / `diag` / `status` | 诊断；`pace` 返回 `ok 3` |
| `home` | 连发 `move(-127,0)` ×25 + `move(0,-127)` ×10，把指针砸进左上角 |
| `move DX DY [SPEED]` | 匀速相对移动（SPEED 1–40，**默认 2**；上游 CLI 不带 SPEED 时自动走线性区）。标定见 [../docs/calibration.md](../docs/calibration.md)：`pixelsPerHidUnit=2.038`、`Span{530,1166}`。P0-9：严格十进制解析，DX/DY 绝对值 ≤ 4096，单次报告数 ≤ 1200 |
| `flick DX DY [SPEED]` | 按下 → 移动 → 松开，无停顿，用于快速滑动；参数校验在按下**之前**完成，非法参数不会变成一次点击 |
| `press` / `release` / `click` / `press_for MS` | 左键；`press_for` 到点自动松开（MS 严格限制 1–60000） |
| `scroll V H` | 滚轮 / 水平滚动；V/H 严格限制 −127–127 |
| `type TEXT` | 逐字节 ASCII 输入，4 s 预算，超时回 `err typed N of M: budget` |
| `key COMBO` | `ctrl+c` / `shift+a` / `alt+tab` / `enter` / `f1`… / `back`(ESC) |
| `reset` | 释放所有按键、修饰键、consumer 控制，可安全重试 |
| `result ID` | 幂等查询最近 8 条回复（reply 丢了不要重发动作） |
| `unpair-cli` | 只清 CLI 配对（NVS），**保留 Android HOGP bond**；回归脚本专用 |
| `unpair` | 清除所有 bond 与 CLI 配对（上游语义，会令 Android 需手动重配） |

**Android 新增**（ColorOS 16 / Android 16 逐键实测通过，见 [P0-6 报告](../docs/p0-findings.md)）：`homescreen`(AC Home→HOME)、`back`(AC Back→BACK)、`recents`(Alt+Tab→RECENT_APPS_SWITCHER)、`volup`/`voldn`(±10 音量)、`menu`、`mute` / `playpause`、`wake`（`REL_X +1/-1` 净零双报告唤醒熄屏，约 235 ms；**零位移报告无效**，详见 [P0-6 报告](../docs/p0-findings.md) 的 wake 节）。

**已删除的 iOS 专属命令**：`abs`、`res`、`fps`、`stream`、`snap`、`bench`、`coex`、`net`、`own`、`ui`、`voice`、`answer`、`picks`、`eject`。

完整协议见 [../docs/protocol.md](../docs/protocol.md)。

## 与电脑侧 host/ 的对接

电脑侧已统一为单一 Python 运行时 `host/`（不再有 TypeScript MCP server / Go daemon 两层）。三种接法：

1. **加密 CLI（推荐）**：`...0010` service 的 PAIR/HELLO/DATA 帧与上游**字节级兼容**（`src/portable/cli_proto.c` 是上游原文件）。`host/cli_client.py` 是 Python 实现，先用 `docs/upstream-cli-vectors.json` 跑 20/20 黄金向量断言，再用 `scripts/p0-7-cli.py` 完成真机 PAIR/HELLO/DATA、6 条加密命令、断连重连只 HELLO（12/12 PASS，`docs/p0-7-cli.json`）。开机 3 分钟内配对。
2. **明文调试**：连 `...0000` service，往 `cmd` 写 `<id> <command>`，订阅 `reply` / `status`。`scripts/ble-probe.py` 是最小示例（基于 bleak）。
3. **两个 central 并存**：`onConnect` 在连接数未满时重启广播，Android 的 HOGP 链路与电脑侧 CLI 可同时在线（`CONFIG_BT_NIMBLE_MAX_CONNECTIONS=3`，P0-7 实测）。

> 上游 CLI 还会期待 video 流、Wi-Fi `net` 命令与 `owner`/`busy` 状态位。本项目没有视频（眼睛在 scrcpy），所以 CLI 的视频相关子命令会失败；**HID 与命令通道完全可用**。移植决策与全部真机坑见 `../docs/PORTING.md`。

## 已知边界

- **FLAG_SECURE**：银行 / 支付 / DRM 页面在 scrcpy、MediaProjection、投屏下都是 GPU 级黑屏，无通用免 root 解法。产品边界里必须写死。
- **中文输入（已实现）**：固件 HID 键盘只有 ASCII，电脑侧 `host/actions.py::paste_text` 用 scrcpy `SET_CLIPBOARD`（`paste=0`，只写剪贴板数据）把 UTF-8 文本送进手机，再由本固件的 `key ctrl+v` 完成粘贴。`adb` / scrcpy 不注入任何输入事件。
- **P0-8 断连安全**：NimBLE-Arduino 2.6.0 的 `onDisconnect(srv, NimBLEConnInfo&, int reason)` 按 `connInfo.getConnHandle()` 区分中心设备。电脑侧 `...0010` / `...0000` central 断开只重置 CLI 会话，**不清除 Android 的 HID 订阅**；HID 订阅者逐个记录在 `ble_hid.cpp` 的 `hidPeers[]`（每个输入报告一个 bit）。任意断连都会 `command_on_disconnect()`：清空命令队列、取消 `press_for` 定时按住、递增 link generation，使断连前排队的命令不会在新链路上执行（host 同样不 replay）。详细原理见 `src/ble_link.cpp` / `src/command.cpp` 注释。
- **P0-9 边界**：`command_push()` 拒绝控制字符与 ≥256 字节的命令行；`runCommand()` 用 `strtol` 严格解析数值（旧 `String::toInt()` 会把 `abc` 静默变 0）；`pace.c` 的无上界报告循环由 `MOVE_MAX_UNITS=4096` / `MOVE_MAX_REPORTS=1200` 兜底；`cli_session.cpp::plain()` 的明文栈缓冲改为 `CLI_PLAIN_CAP=96` 并显式截断（最长的内置错误 78 B，旧 `out[80]` 只剩 1 B 余量）。电脑侧另有 `host/validate.py` 做同源校验。
- **`unpair` 与 `unpair-cli` 已拆分（2026-11-28）**：`ble_unpair_cli()` 只调 `cli_session_forget_all()` 清 CLI 配对、不动 bond；`ble_unpair()` 在此基础上再调 `NimBLEDevice::deleteAllBonds()`（上游全清语义保留）。`scripts/p0-7-cli.py` 改用 `unpair-cli`，因此 RTS 硬复位后 Android 凭 bond 自动重连，不再需要手动配对。**只有显式发 `unpair` 才会清掉 Android bond**。
- **Windows 桌面探测（P0-7 已解决）**：Windows 把 HOGP 设备接管为系统蓝牙鼠标时，板子停止广播、WinRT 只返回缓存的标准服务，`...0000` / `...0010` 都看不到。先在 Windows 蓝牙设置里**忘记该设备**，板子重新广播后 `bleak` 就能看到全部厂商服务（P0-7 实测 `...0010` 的 `0011/0012/0013` 三个特征齐全）。固件侧另修了 `onConnect` 连接态继续广播，避免被单个 central 独占。同进程断开重连会触发 WinRT `ERROR_OPERATION_ABORTED`，`scripts/p0-7-cli.py` 把重连放进全新 Python 进程规避。
- **Recents（已验证）**：Android 没有标准 HID "Recent Apps" usage，`recents` 走键盘 `Alt+Tab`，在 ColorOS 16 上触发 `KEY_GESTURE_TYPE_RECENT_APPS_SWITCHER` 并打开任务卡片。`key esc` 是 `CLOSE_ALL_DIALOGS`、`menu` 是 `KEY_COMPOSE`，**都不能当返回/最近任务用**；返回只用 `back`。
- **`type` 超长文本**：4 s 预算约 250 字节，客户端应分块发送。
- **绝对坐标**：不提供。Digitizer `0x0D` 绝对触控作为后续可选探测档，不作默认假设。

## 目录（firmware/ 局部）

```
platformio.ini              ESP32-WROOM-32E / Arduino / NimBLE-Arduino 配置
src/main.cpp                setup / loop
src/config.h                编译期常量、UUID、Android 键位
src/hid_descriptor.h        手写 HID Report Descriptor（不依赖 TinyUSB）
src/ble_hid.cpp/.h          HOGP 输入报告、断连释放、失败重试
src/ble_link.cpp/.h         GATT 双 service + 连接态持续广播 + status 心跳
src/cli_session.cpp/.h      上游 CLI 加密会话（单 peer 精简版）
src/command.cpp/.h          命令 DSL 执行器、队列、result 幂等
src/portable/               上游原样移植：cli_proto.c/h、pace.c/h
LICENSE.upstream / NOTICE.upstream
```

协议、P0 实测报告、标定数据、上游协议原文统一在**项目根** `docs/`；P0 取证脚本在根 `scripts/`；截图证据在根 `tools/p0-captures/`；电脑侧运行时在根 `host/`。
