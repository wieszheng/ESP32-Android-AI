# 移植决策与真机实测记录（原：移植 Go daemon）

> **状态（2026-11-28）**：电脑侧技术栈已定为**纯 Python**（`host/`），上游 Go daemon
> 与 TypeScript MCP 层已从主结构移除，历史代码见 git commit `f5a343f` / `16ec0b7`。
> 本文件保留为**移植决策 + P0 真机实测坑的记录**，供 P1 的 Python 实现参考；
> 文中提到的 `.go` / `src/*.ts` 路径均属历史，不再存在于工作树。
> 路径已按单一项目结构更新：`docs/` 下的文件互相引用直接写文件名，`scripts/`
> 在上一级。

原文背景：这里曾是 `esp32-iphone-agent/cli` 的**未改造基线**（82 个文件），
保留上游代码原样便于对照与合并后续修复；下面按优先级列出当时的改造点，
目标是通过 TCP 与电脑侧 MCP server 对接。

## 0. 前置

- `go.mod` 的 module 名仍是 `github.com/onehumanbeing/esp32-iphone-agent/cli`，可先原样编译。正式发版时改名为自己的模块，并批量替换 import 路径。
- 保留 `LICENSE.upstream` / `NOTICE.upstream` 与源码里的版权头；派生项目 README 必须署名（见根 README）。

## 1. 让 TypeScript 能连上（P0，必做）

`internal/daemon/client.go` 的 `SocketPath()` + `internal/daemon/server.go:473` 的 `net.Listen("unix", path)` 在 Windows 上与 Node 的 IPC 路径不通用。

- 给 `Server` 增加 `ListenAddr string` 字段；在 `listen()` 里优先 `net.Listen("tcp", "127.0.0.1:27201")`，可用 `ANDROID_AGENT_LISTEN` 覆盖，仅绑定 loopback。
- 保留 unix socket 作为 macOS/Linux 可选项（`ANDROID_AGENT_TRANSPORT=unix`）。
- 线协议**不要改**：仍是一行 `Request` JSON 进、一行 `Response` JSON 出。`src/daemon-client.ts` 已按此实现。
- `config.Dir()` 的目录名从 `esp32agent` 改为 `androidagent`（或读 `ANDROID_AGENT_HOME`），避免与上游 CLI 抢配置。

## 2. 换掉视频源（P1，最大改动）

上游的画面来自板子转发的 AirPlay H.264（BLE `video` 特征 / Wi-Fi UDP）。Android 版画面走 **scrcpy / ADB，完全不经过板子**。

- `internal/daemon/conn.go`：删掉 `re *video.Reassembler`、`dec *video.Decoder`、`config []byte`、`gop []video.AU`、`subs/frameSubs/wake` 这套面向 BLE 分片的重组逻辑；改成一个 `FrameSource` 接口：

  ```go
  type FrameSource interface {
      Frame() image.Image          // 最新一帧
      Fresh(ctx, since, timeout) image.Image
      Settled(ctx, quiet, least, most time.Duration)
      Live() bool
  }
  ```

  `pointer.Screen` 已经是这个形状，直接实现即可。

> **现状注记（2026-11-29 重构）**：下面的 P2「低延迟档」已被**整体移除**。
> 常驻 H.264/ffmpeg 视频流带来冷启动首帧回退、HOGP takeover 后 0 帧、
> ~100 MiB 依赖与动画中间帧问题。当前运行时回到 **P1 按需取帧**，但加了
> 稳态判定（连续 screencap + 64px 指纹环），见 `host/screen_source.py`；
> `host/scrcpy.py` 只剩 `video=false audio=false control=true` 的
> CONTROL-ONLY 剪贴板通道。本节保留为**上游 wire format 的历史实测记录**
> （`raw_stream=true` 的裸 Annex-B H.264 协议结论仍然正确），不再是运行时说明。

- 新增 `internal/video/scrcpy.go`，两档实现：
  - **P1 简单档**：`adb exec-out screencap -p` 循环取帧（PNG，约 200–500 ms/帧，零依赖，先把闭环跑通）。
  - **P2 低延迟档（已由 `host/scrcpy.py` 实现，2026-11-28 真机 22/22；**2026-11-29 已移除**）**：不用 `scrcpy` 客户端二进制，直接把 `scrcpy-server-v3.3.1` push 到 `/data/local/tmp/scrcpy-server.jar`，以 `app_process` 启动，`tunnel_forward=true` 依次 accept `video → control` 两个 socket（本工程 `audio=false`），码流交给 ffmpeg 解码。**v3.3.1 实测结论（已读上游 `Streamer.java` / `Options.java` 源码确认）**：
    - `raw_stream=true` 会同时关掉 `sendDeviceMeta` / `sendFrameMeta` / `sendDummyByte` / `sendCodecMeta`，剩下的是**裸 Annex-B H.264**（`00000001 67...` 起始码 + SPS/PPS），**不是 4 字节长度前缀的 NAL，也没有 12 字节 video header**。旧版本里「64-bit codec metadata / 4B length prefix」的说法是错的，ffmpeg 直接用 `-f h264 -i pipe:0` 即可。
    - 非 `raw_stream` 时 `writeVideoHeader()` 才是 12 字节 `codec id + width + height`（大端），`writeFrameMeta()` 是 `ptsAndFlags(8B) + packetSize(4B)`；本工程不走这条路径。
    - `cleanup=false` 必须显式设置：v3.3.1 默认 `cleanup=true` 会在退出时 `CleanUp.unlinkSelf()` 删掉设备上的 jar，是早期 `Aborted rc=134` 的根因之一。
    - `max_size=0` 保持物理分辨率 1080×2376；`pointer.py` 的标定基于物理像素，缩放会让 tap 静默错位。
    - ffmpeg 管道坑：`-fflags nobuffer -flags low_delay` 在本机 build 上对 piped raw H.264 输出 0 帧；默认 probe size 会等更多数据，需 `-probesize 32768`；stdout 用 `read1(65536)` 而不是 `read(n)`。`adb shell` 启动 server 必须 `stdin=DEVNULL`，且 `adb forward` 会立即接受本地连接、需约 1.2 s 等设备端 `LocalServerSocket` 起来，否则 video/control socket 错位。
    - 中文走 control socket 的 `SET_CLIPBOARD`（type 9，`sequence>0`、`paste=0`、4B 长度 + UTF-8），只写剪贴板数据，粘贴动作由 BLE HID `Ctrl+V` 完成。
  - 上游 `internal/video/ffmpeg.go` 的解码封装可以保留复用。

- `internal/daemon/ops.go`：`videoState()` 里的 `errMirroring` / `errFrozen` 和 `st["ap"] == "streaming"` 是 AirPlay 状态，全部替换成 `FrameSource.Live()` 检查；错误文案改为「检查 adb 连接 / scrcpy 是否在跑 / 开发者选项 USB 调试」。
- `internal/daemon/conn.go` 的 `snap` 命令（请求当前 GOP）删除；取不到帧时改为等待下一帧或重连 adb。

## 3. 命令集调整（P2）

`internal/app/app.go` 与 `internal/daemon/server.go` 的 `Do()`：

| 动作 | 处理 |
|---|---|
| `screenshot` / `tap` / `longpress` / `swipe` / `text` / `keys` / `button` | 保留原逻辑，坐标仍走 `internal/pointer` |
| `info` | 精简字段：只报 `cmd`（BLE 命令链路）、`hid`（Android 蓝牙配对）、`video`（scrcpy）、`pointer` 校准质量。删 `ap/fz/udp/lost/own` |
| `calibrate` | 保留，见第 4 节 |
| `scroll` | **新增分支**：把 `pts=[x,y]`、`text=<amount>` 转成固件 `scroll A B` |
| `wake` | **新增分支**：转成固件 `wake`（`REL_X +1/-1` 净零双报告，唤醒熄屏屏幕）；截图全黑 / AOD 时先调它，等 ~300 ms 再取帧。**不要用音量键唤醒**（AOSP 音量键不是 wake key，实测 PASS/FAIL 见 `p0-6-wake-alts.json`） |
| `button BACK/RECENTS/APP_SWITCH` | **新增分支**：转成 Consumer Control HID usage（iOS 忽略蓝牙 Home 键，Android 支持） |
| `listen*`、`net join/hotspot`、`screencapture` | 可删或保留为空实现；Android 版没有 AirPlay 音频与板子 Wi-Fi 配网需求 |

## 4. 指针校准：Android 与 iOS 的差异（P2，关键）

**已在真机标定完成**（OPPO Find X7 Ultra / ColorOS 16 / 1080×2376），数据见
`calibration.md`，复跑用
`../scripts/calibrate.py` 与 `calibrate-focus.py`。

- **不要调 `Calibrate()`**。上游它靠 `findPointer()` 在视频帧里找鼠标光标，
  但 Android `screencap` / scrcpy 抓不到 PointerController 光标层，必然 `ErrNotFound`。
  改为按设备预设 `Span{W:530, H:1166}`，`New()` 时直接载入。
  （坐标其实**可读**：`dumpsys input` 的
  `hoveringPointers=[Pointer(id=0, MOUSE) at (x, y)]`，精度 0.001 px。）
- **`pixelsPerHidUnit = 2.038`** → `Span.W = 1080/2.038 ≈ 530`、`Span.H = 2376/2.038 ≈ 1166`。
  实测 `d = 2.03973·N − 0.877px`，R²=0.999986，重复性 ±0.005，回程误差 0 px。
- **SPEED 固定 2**：固件 `src/config.h` 的 `STEP` 已由 10 改为 2（`STEP_MS=8`）。
  `moveXY` 发的是不带 SPEED 的 `move %d 0`，所以本层**一行都不用改**就自动落在线性区。
  velocity = 2/0.008 = 250 单位/s < `lowThreshold=500` → `scale=1.0`；
  SPEED=10 有约 28 px 起步偏置，≥20 触发加速（k 3.65~5.32），≥40 被固件 clamp 且不可预测。
- `CalibrationMove=200` 与 `FinishCalibration()` 口径一致：200 单位落在 x=0.378，
  `Span.W = 200/0.378 = 529` ✅。`AimTolerance=0.008`（≈8.6 px）远大于实测 ±1 px 噪声。
- `RehomeEvery=10` 可放宽（实测回程 0 误差），减少归零等待；
  `FreshWait=3s` / `ChangeWait=5s` 是 iOS AirPlay 的，Android scrcpy 35–70 ms 可大幅下调。
- 代价：低 velocity 下每单位约 4 ms，跨整屏约 2–7 s。这是
  `PointerVelocityControl` 的硬约束，不能靠"减少 report 数"绕开。
- `seen` / `Fix()` 在线落点校正保留，无效 tap 的 `landed` 继续回注模型。
- `Hold`(250 ms) / `TapGap`(150 ms) 是 iOS 无动量滑动用的，Android 可下调，实测后再改。
- **换 ROM / 换设备 / 用户改了 `pointer_speed` 必须复跑标定脚本**。

## 5. 可以原样保留的部分

`internal/proto/`（X25519 + HKDF + AES-GCM 会话与重放计数）、`internal/ble/`（CLI 服务 `0010` 的发现与双广播身份）、`internal/config/`、`internal/history/`、`internal/intent/`、`internal/memory/`、`internal/daemon/{server,conn,record}.go` 的会话/空闲退出/日志骨架。这些与设备平台无关，是这次复用价值最高的部分。

## 6. 明确不做的

- 不引入 `adb shell input tap` 等注入式动作：所有手势必须走 BLE HID（硬件级输入，规避 App 的注入检测）。ADB 只读帧。
- 不实现 iOS App 侧的 planner/actor 双模型、灵动岛、Live Activity。
- 不处理 `FLAG_SECURE` 绕过：银行/支付/DRM 页面黑屏是 Android 的 GPU 级限制，产品文档写清边界。

## 7. 按键策略表（P0-6 真机实测，ColorOS 16 / Android 16）

Go daemon 的 `button` 请求（MCP `press_button`）必须按下表翻译成固件命令，依据
`p0-6-key-matrix.csv`：

| MCP button | 固件命令 | HID 通道 | 实测框架层事件 |
|---|---|---|---|
| `HOME` | `homescreen` | Consumer `AC Home 0x0223` | HOME (`scanCode=172`) |
| `BACK` | `back` | Consumer `AC Back 0x0224` | `KEY_GESTURE_TYPE_BACK` |
| `RECENTS` / `APP_SWITCH` | `recents` | **Keyboard `Alt+Tab`**（无标准 HID usage） | `KEY_GESTURE_TYPE_RECENT_APPS_SWITCHER` |
| 音量 | `volup` / `voldn` | Consumer `0xE9` / `0xEA` | `STREAM_MUSIC streamVolume` ±10 |

**禁止**用 `key esc`（`KEY_ESC` → `CLOSE_ALL_DIALOGS`）或 `menu`（`KEY_COMPOSE`）
顶替 `BACK` / `RECENTS`；`key back` 只是 ESC 的键名别名，不是返回键。
判定 `RECENTS` 成功**不能看 `mCurrentFocus`**（Overview 归属 Launcher，与回桌面同名），
应看 `dumpsys input` 的 `KEY_GESTURE_TYPE_RECENT_APPS_SWITCHER` 或画面里的任务卡片。

## 8. `wake`（P0-6 熄屏验证，ColorOS 16 / Android 16）

MCP `wake` → `Request{cmd:"wake"}` → 固件 `wake`。熄屏时截图是黑的 / 只有 AOD，
Agent 必须先 `wake`、等 ~300 ms 再取帧，否则整个 loop 建立在黑屏上。

- 固件 `wake` 发 `REL_X +1` 与 `REL_X -1` 两个报告（间隔 `WAKE_GAP_MS=20`），
  **净零位移**：不点击、不导航、不改音量、指针不残留偏移。
- **不能发零位移报告**：Linux `hid-input` 直接丢弃全零相对报告，
  `getevent -l` 看不到任何 `EV_REL`，框架层不会 `wakeUp`。修复前实测 FAIL，
  修复后 PASS（约 235 ms），证据见
  `p0-6-wake-before-fix.json` 与
  `p0-6-wake.json`。
- **不能用音量键唤醒**：`volup` 阴性对照 FAIL（键到内核但屏幕不亮、音量未变）。
  非零位移 / 非音量按键都能唤醒，但 `click` / `homescreen` 会点击或回桌面，
  不选。候选全表见 `p0-6-wake-alts.json`。
- 熄屏态在 ColorOS 上是 `mWakefulness=Dozing`（不是 `Asleep`），
  `Display State` 走 `DOZE_SUSPEND → OFF`；判据用 `mWakefulness` +
  `mLastWakeTime` 增量，别只看 `mCurrentFocus`。

## 9. 加密 CLI 链路（P0-7 真机实测 PASS）

Go daemon 可直接走固件 `...0010` 的 PAIR/HELLO/DATA 通道：上游
`internal/proto` 已实现这套帧，**无需改动**。固件侧 P0-7 已用 Python 复刻
客户端完成端到端验证：

- 上游黄金向量 20/20 断言通过（X25519 → HKDF-SHA256 → AES-128-GCM，
  **12 字节 tag**，AAD = `[type][ctr u32 LE]`）；
- PAIR/HELLO/DATA 全链路、6 条加密命令、`'s'` status 流、未知客户端被拒、
  断连重连只 HELLO 不重新 PAIR，**12/12 PASS**；
- 结果 `p0-7-cli.json`，脚本
  `../host/cli_client.py` 与 `../scripts/p0-7-cli.py`。

**对接要点**：

- 配对窗口只在开机 3 分钟内允许 PAIR，但 **HELLO 不受窗口限制**；配对存
  NVS，板子重启后仍在（启动日志 `cli: 1 paired client(s)`）。
- DATA 帧的 type 字节是 GCM AAD 的一部分，`open` 时必须保留完整帧；
  只有 PAIRED/WELCOME/ERROR 才剥掉首字节。
- 板子 `onConnect` 在连接数未满时继续广播，Android 的 HOGP 链路与电脑 CLI
  可同时在线（`CONFIG_BT_NIMBLE_MAX_CONNECTIONS=3`）。
- Windows 若把 HOGP 设备接管为系统鼠标，先在蓝牙设置里**忘记设备**再连；
  同进程断开重连会触发 WinRT `ERROR_OPERATION_ABORTED`，重连要换新进程。

## 10. NimBLE-Arduino 1.4.x → 2.6.0 / espressif32 8.0.0 迁移（2026-11-28）

用户要求把固件依赖升到最新，两个包必须**一起升**（NimBLE 2.x 要求
Arduino core 3.x / IDF 5.x）：

| | 升级前 | 升级后 |
|---|---|---|
| espressif32 | 6.13.0 | **8.0.0** |
| Arduino-ESP32 core | 2.0.17 | **3.3.12** |
| ESP-IDF | 4.4 | **5.5.x** |
| GCC | xtensa-esp32-elf 8.4.0 | **xtensa-esp-elf 14.2.0** |
| NimBLE-Arduino | 1.4.3 | **2.6.0** |

**破坏性 API 变化（已按 2.6.0 tag 的真实头文件逐项核对、适配）**：

- `onConnect(NimBLEServer*, NimBLEConnInfo&)` /
  `onDisconnect(NimBLEServer*, NimBLEConnInfo&, int reason)`；无参和
  `ble_gap_conn_desc*` 重载全部删除。1.4.x 会**同时调用**两个重载，所以当时只能
  覆盖一个；2.x 只有一个，不再有双调用陷阱。句柄改从
  `connInfo.getConnHandle()` 取。
- `onWrite(c, NimBLEConnInfo&)` / `onSubscribe(c, NimBLEConnInfo&, uint16_t)`
  同理。
- HID setter 改名：`reportMap`→`setReportMap`、`manufacturer`→`setManufacturer`、
  `pnp`→`setPnp`、`hidInfo`→`setHidInfo`、`inputReport(n)`→`getInputReport(n)`、
  `outputReport(n)`→`getOutputReport(n)`；`setBatteryLevel()` 多一个 `notify`
  默认参数。
- `NimBLEHIDDevice` 构造函数即自动创建 `0x180a/0x1812/0x180f` 服务，
  `startServices()` 变成 deprecated 空操作；各 `NimBLEService::start()` 也不再
  需要，`server->start()` 统一启动。
- 断连后**不再自动重启广播**：须显式 `server->advertiseOnDisconnect(true)`，
  否则「Android HOGP + 电脑 CLI 双 central」的第二条链路连不上（P0-7 核心条件）。
- `setScanResponse()` → `enableScanResponse()`。
- `NimBLEServer::setCallbacks(cb, deleteCallbacks = true)` 默认会 `delete` 回调
  对象；本工程用 `static` 回调，必须传 `false`，否则析构时崩。
- NimBLE 自带 `m_subscribedVec` 断连时**不清理**，因此 P0-8 的 `hidPeers[]`
  按 `conn_handle` 自行记账仍然必需，不能改用 `getSubscribedCount()`。

**工程环境坑**：espressif32 8.0.0 多一个
`framework-arduinoespressif32-esp32-libs @ ~3.3.12`（`platform.json` 里标
`optional: true`，但 arduino 框架链接必需），内含 esp-matter 超长路径头文件，
Windows 需启用 `HKLM\SYSTEM\CurrentControlSet\Control\FileSystem\LongPathsEnabled=1`
才能解压；PlatformIO IDE 扩展的后台进程会独占 `.pio/packages.lock`，CLI 构建
可用一次性 `sitecustomize` 旁路锁（只放进本次编译的 `PYTHONPATH`，不改任何
PlatformIO 安装文件）。

**2026-11-28 评估结论**：`LongPathsEnabled` **保持 1，不回退到 0**。实测
`.pio/packages/framework-arduinoespressif32-esp32-libs` 下仍有 **72 条绝对长度
>260 字符**的路径（`espressif__esp_matter/connectedhomeip/...` 头文件），改回 0
会让 PlatformIO / 编译器无法访问这些文件；保留该开关无副作用。

**状态**：源码已适配、静态守卫 `scripts/p0-89-probe.py` **81/81**（12 条
2.x 迁移守卫 + 6 条 plain/重连防回归守卫 + 5 条 `unpair` 拆分守卫）；
2026-11-28 已完成 `erase + upload` 真机烧录并重新配对，Android 自动重连后
双 central (`peers: 2`) 与 HID 均验证通过。

## 11. 烧录后新发现的两个 2.x 坑（已修复）

- **连接后广播不重启**：2.x 的 `NimBLEAdvertising::start()` 在
  `ble_gap_adv_active()` 为真时直接返回，`onConnect` 回调里的重启因此空转
  （1.4.x 无此提前返回）。必须在主循环里幂等重试（`ble_poll()` 每秒一次、
  连接数未满时），否则 Android 连上后电脑侧再也扫不到板子。
- **WinRT GATT 缓存**：Windows 把板子当 HID 接管后在
  `BTHPORT\Parameters\Devices` 留下设备记录并缓存旧特征句柄，导致
  `get_gatt_services_async` 超时或 notify 订阅失效。host 侧统一用
  `cli_client.ble_connect_kwargs()` 传 `BluetoothCacheMode.UNCACHED`。
- **plain `...0000` 调试通道**此前记为「不通」，**归因已更正并修好**：真因是
  host 在 GATT 写入尾部多加 `\n`，被 P0-9 的控制字符守卫静默拒绝，与
  NimBLE 2.x / WinRT 缓存无关。另外「硬杀 worker 后重连失败」是 WinRT ACL
  释放竞态，需 5 s 冷却（`resilience.py::LINK_RELEASE_S`）。详见
  `docs/regression-2026-11-28.md` 末节。
