# MCP server ↔ daemon 协议

> **状态（2026-11-28）**：P1 已改为单一 Python 运行时（`host/daemon.py` over stdio），
> 不再有独立的 TCP/Go daemon 进程。本文的 **Request / Response 形状与 MCP 层约定
> 继续有效**（`host/daemon.py` 的 `build_request()` 保留同一契约，`scripts/p1-probe.py`
> 对此做断言）；文中提到的 `tcp` / `unix` 传输与 Go `server.go` 改造属历史背景。
>
> **P1-enhanced 更新（当时状态）**：当时 `TOOLS` 为 **24 个（12 设备 + 12 本地）**，新增
> `paste_text`、`video_status`、`link_status` 与 `intent_save` / `intent_delete` /
> `intent_run` / `intent_export` / `intent_import`。所有外部参数先过
> `host/validate.py`（P0-9）；真实 BLE 链路跑在 `host/link_worker.py` 的全新子进程里，
> 由 `host/resilience.py` 自动重连，被中断的设备命令**不自动 replay**。
> `screenshot` 的 `data` 现在多两个字段：`source`（`scrcpy` / `screencap` / `mock`）
> 与 `mock`。
>
> **E 组更新（2026-11-28）**：工具数量仍为 **24**。`paste_text` 现在允许
> LF/TAB/CR 的多行剪贴板文本并多返回 `lines`（`type_text` 仍拒绝所有控制字符、
> 仅 ASCII）；`device_info` 多返回 `calibration`（E8 健康评估），`calibrate` 多返回
> `health`；`video_status` 多返回 `sourceResolution` / `resolutionMismatch` /
> `calibrationHint`。连接阶段由 `host/hogp_guard.py` 检测 Windows HOGP 接管，
> 失败信息附带中文处置建议。新增的离线守卫是 `scripts/e-probe.py`（84/84），
> 真机 smoke 是 `e6-tools-smoke.py`（56/56）、`e7-link-stress.py`（32/32）、
> `e9-hogp-check.py`。
>
> **G 组更新（2026-11-29）**：`TOOLS` 变为 **26 个（14 设备 + 12 本地）**，
> 新增 `path` / `circle` 连续笔画工具；`scroll` 新增 `pan` 参数（横向 AC Pan，
> 与纵向 Wheel 同报一帧）。固件未改、未重新烧录：上游 Actor 的 `path`/`circle`
> 只存在于 App 层，host 侧 `strokes.py` 把它们离散成 `press` + N 条原子 `move`
> + `release`。离线守卫 `scripts/g-probe.py`（130/130），真机 smoke
> `scripts/g-stroke-smoke.py --transport ble`（29/29）。
>
> **P0-2 更新（2026-11-29）**：工具数仍为 **26**。`screenshot` 的 `data` 多
> 4 个字段（`observationId` / `frameTime` / `observationTtlSeconds` /
> `observationStrict`），12 个输入类工具的 schema 多一个可选
> `observation_id`。契约细节见下文「Observation 契约」；离线守卫
> `scripts/p0-observation-probe.py`（38/38）。
>
> **P0-3 更新（2026-11-29）**：`TOOLS` 变为 **28 个（14 设备 + 14 本地）**，
> 新增两个本地工具 `device_status`（能力协商 + 一次性健康快照）与
> `stop`（急停：作废全部观察 + 固件 `reset` 释放按住的 HID 键/按钮）。
> 详见下文「能力协商与急停」；离线守卫 `scripts/p0-status-probe.py`（40/40）。
>
> **取帧 / 恢复重构（2026-11-29，28 工具契约不变）**：
> - **移除常驻 H.264/ffmpeg 视频流**。`screenshot` 的 `source` 恒为
>   `screencap`（真机）/`mock`（离线），不再有 `scrcpy` 帧。新增稳态证据字段
>   `stable` / `stabilityReason` / `meanFrameDelta` / `frameSamples` /
>   `settledSeconds` / `captureMode`（=`on-demand-stable-screencap`）；
>   `stable=false` 时附 `warning` (`STALE:`)。**软超时只在采够
>   `STABLE_FRAME_COUNT=3` 帧后才生效**（慢速无线 adb 单帧可达数秒，
>   旧逻辑 2 帧就超时会把「不可判定」误报成 STALE，外部 Agent 永远
>   不敢动作）；`FRAME_CAPTURE_MAX_SAMPLES=12` 是硬上限兜底。
>   抓帧走 `asyncio.to_thread`，不阻塞 stdio 事件循环。
>   `video_status` 是历史工具名，现报
>   `mode/captureMode/video=false/ffmpeg=None/clipboardWrites/ready`。
> - **`initialize` 返回 `instructions`**：把 observe→act→confirm loop 写进
>   协议本身；`stable=false` 不动作、离线查 `link_status`。
> - **错误可操作化**：`tools/call` 出错时 content 追加
>   `{"type":"text","text": json({"diagnosis": {...}})}`；`link_status`
>   也带 `diagnosis` / `phase` / `recoveryActive` / `nextRetryS`。
> - **永久后台恢复**：`host/resilience.py` 的 `RECOVERY_FOREVER` 后台循环
>   带 capped backoff 持续重连，工具调用**不等待** WinRT ACL 冷却
>   （`TOOL_CALL_RECOVERY_WAIT_S=0`）；不再有 `reconnect exhausted`。
>   见 `host/diagnostics.py` 与 `AGENTS.md` §9 / §12b。

## 传输

| 模式 | 地址 | 适用 |
|---|---|---|
| `tcp`（默认） | `127.0.0.1:27201` | 全平台，尤其 Windows（Go 的 AF_UNIX 与 Node IPC 路径不通用） |
| `unix` | `ANDROID_AGENT_SOCKET` | macOS / Linux |
| `mock` | 进程内 | 无硬件时验证 MCP 契约 |

Go 侧需改造 `internal/daemon/server.go` 的 `net.Listen("unix", path)`，增加 `net.Listen("tcp", ...)`，见 `PORTING.md` §1。**线协议不变**：一条连接一个请求，一行 JSON 进、一行 JSON 出。

## Request（`src/protocol.ts` → Go `daemon.Request`）

| 字段 | 类型 | 说明 |
|---|---|---|
| `cmd` | string | 命令名，见下表 |
| `device` | string? | 多板时指定 board id |
| `pts` | number[]? | 截图像素坐标：`[x,y]` 或 `[x1,y1,x2,y2]` |
| `text` | string? | 文本 / 按键名 / 扩展参数 |
| `ms` | number? | longpress 时长 |
| `format` / `quality` / `scale` / `max_size` | | screenshot 参数 |
| `aim` | boolean? | 点击前定位并修正指针 |
| `count` | number? | 连续点击次数 |
| `pan` | number? | `scroll` 横向 AC Pan，−127–127（`build_request` 记录为 `pan`） |
| `r` | number? | `circle` 像素半径 |
| `strokePoints` | number? | `path` 的点数（history 只记数量，不整条落盘） |
| `step` / `segments` | number? | 笔画的 HID step / 圆采样段数 |
| `observationId` | string? | `build_request` 把动作的 `observation_id` 记入 history（只记 id，不记帧数据）；见 P0-2 |

## Response（Go `daemon.Response`）

```json
{"status":"ok","data":{...}}
{"status":"error","error":"..."}
```

`screenshot` 的 `data` 形如（**2026-11-29 起为按需稳态取帧**）：

```json
{"format":"png","data":"<base64, 无 data: 前缀>","width":1080,"height":2376,
 "meanLuma":77.9,"mock":false,"source":"screencap",
 "stable":true,"stabilityReason":"stable","meanFrameDelta":0.4,
 "frameSamples":3,"settledSeconds":0.18,
 "captureMode":"on-demand-stable-screencap","screenOff":false,
 "observationId":"obs-0001-1a2b3c4d","frameTime":"2026-11-29T06:50:12.345",
 "observationTtlSeconds":60.0,"observationStrict":false}
```

`source` 为 `screencap`（真机，按需 `adb exec-out screencap -p`）/ `mock`（离线）；
**不再有 `scrcpy` 帧**（H.264 视频流已移除）。`stable=false` 或存在
`warning: "STALE: ..."` 时，外部 Agent 不得基于该帧动作，须重新 `screenshot`。

MCP `tools/call(screenshot)` 会把它转成 `{type:"image", data, mimeType}` + 一行尺寸说明；其余工具把 `data` 序列化成 text content。动作类响应建议带 `changed` 与 `landed`，供 Agent 下一轮自校正。

## 命令映射

| MCP tool | `cmd` | 备注 |
|---|---|---|
| `screenshot` | `screenshot` | `format: "png"` |
| `tap` | `tap` | `pts:[x,y]`, `count`, `aim` |
| `longpress` | `longpress` | `pts:[x,y]`, `ms` |
| `swipe` | `swipe` | `pts:[x1,y1,x2,y2]` |
| `type_text` | `text` | ASCII only，逐字节 HID 键盘 |
| `paste_text` | `paste` | `text` 为 UTF-8；scrcpy `SET_CLIPBOARD` 写剪贴板数据（`paste=0`），再由 BLE HID `Ctrl+V` 粘贴。**adb 不注入输入** |
| `press_key` | `keys` | `text` |
| `press_button` | `button` | `text`: HOME / BACK / RECENTS / APP_SWITCH / VOLUP / VOLDN / MUTE / PLAYPAUSE |
| `scroll` | `scroll` | **[daemon 扩展]** `pts:[x,y]`, `text=<amount>`（纵向 Wheel lines）、`pan=<h>`（横向 AC Pan），各 −127–127；固件命令 `scroll V H` |
| `path` | `path` | **[G 组新增]** `strokePoints=<2..20>`，像素点列；host 翻译成 `press` + N×`move dx dy step` + `release`（每条边独立，长边按预算拆分） |
| `circle` | `circle` | **[G 组新增]** `pts:[cx,cy]`、`r`（像素半径）、`segments`（8–48，默认 36）；闭合多边形，同样走 held-button stroke |
| `device_info` | `info` | 需精简字段（见 PORTING.md §3） |
| `calibrate` | `calibrate` | 复用上游实现 |
| `wake` | `wake` | `REL_X +1/-1` 净零双报告，熄屏唤醒 |
| `link_status` | `link_status` | 本地工具，报告 transport / connected / reconnects / phase / recoveryActive / recoveryAttempts / nextRetryS / diagnosis（可操作错误分类） |
| `video_status` | `video_status` | **[历史工具名]** 本地工具，报告按需取帧模式 `mode` / `captureMode` + control-only 剪贴板通道（`video=false` / `ffmpeg=None` / `clipboardWrites` / `ready` / 分辨率）；无解码帧、无 ffmpeg |
| `intent_run` | `intent_run` | 本地工具，replay 0-1000 屏幕单位的配方步骤 |
| `device_status` | — | **[P0-3]** 本地工具，能力协商 + 健康快照，不发板子命令 |
| `stop` | — | **[P0-3]** 本地工具，急停：作废全部观察 + 固件 `reset` 释放 HID |

**本地工具（14 个）**不产生设备 Request，由 Python 进程直接读写配置目录：
`history_show`、`intent_list`、`intent_show`、`intent_save`、`intent_delete`、
`intent_run`、`intent_export`、`intent_import`、`device_status`、`stop`、
`link_status`、`video_status`、`memory_recall`、`memory_add`。`intent_*` 写入端做原子落盘
（`host/intents.py`），步骤保存时即经 `host/validate.py` 校验（动作白名单、
坐标 0-1000、控制字符、长度、密钥/验证码拒绝）。

## MCP 层

- 传输：stdio 上的 JSON-RPC 2.0，一行一消息；**stdout 只输出 JSON-RPC，日志全部走 stderr**。
- **编码：两端都必须是显式 UTF-8 字节，不能依赖 OS locale**。写端
  `_write_utf8()` 写 `sys.stdout.buffer`；读端 `_read_utf8_line()` 从
  `sys.stdin.buffer` 读字节再 `.decode("utf-8")`。Windows CI 的 cp1252 曾让
  中文 UI selector 静默变成乱码并解析成 `target=None`（L4 交互模式踩到）。
  `daemon.py` / `task_runner.py` / `link_worker.py` 三处读端都已统一，
  `scripts/l1l4-probe.py` 有静态守卫防止回退成 `sys.stdin.readline`。
- 方法：`initialize`（`protocolVersion: "2025-06-18"`）、`ping`、`tools/list`、`tools/call`、`resources/list`、`prompts/list`、`logging/setLevel`。
- 无 `id` 的通知（如 `notifications/initialized`）不回复。
- 请求按到达顺序串行处理，保证「截图一定跟在它前面的 tap 之后」。
- **启动与设备解耦**：`initialize` / `tools/list` 在进程启动后毫秒级返回，
  BLE / scrcpy / 标定由 `Runtime.boot()` 后台任务完成；就绪状态由
  `device_status.startup`（`initializing → ready`）与 `link_status` 上报，
  **不得把硬件冷启动放在握手之前**。host 侧所有 `subprocess.run` 必须带
  `stdin=DEVNULL`，否则 `adb shell` 会吞掉 client 发来的第一行 JSON-RPC。
- `tools/call` 的错误以 `result.isError = true` 返回，不用 JSON-RPC error。

## 工具分发注册表（架构 S 级，2026-11-29）

`host/daemon.py` 里 `TOOLS` 是对外 schema（28 工具），`HANDLERS` 是每个工具
如何产出 data 的注册表；**新增工具只需改这两处**。
`DEVICE_TOOLS` / `LOCAL_TOOLS` / `INPUT_TOOLS` / `ASYNC_LOCAL_TOOLS`
以及 `observation_id` 的 schema 注入全部由 `HANDLERS` 派生，不再手抄列表。

| `ToolHandler` 字段 | 含义 |
|---|---|
| `fn` | `(rt, args) -> dict` 或 awaitable；`Runtime.call` 统一 `await` |
| `kind` | `device` 才写入 `history.jsonl`；`local` 是纯配置读写 |
| `binds` | 发 HID 报告前必须通过 `ObservationStore.validate()`；成功后消费 |
| `content` | `image` 走 text + image 两段 content，由 `format_tool_content()` 定型 |

`Runtime.call` 只做通用编排（查表 → 校验观察 → 调 handler → 成功消费 →
设备工具记 history），**不含任何 `if name == ...` 业务分支**；`MCPServer.handle`
是纯协议层，不认识业务工具名。离线守卫 `scripts/s-handlers-probe.py`（38/38）
静态断言注册表完整性、协议层解耦，并在 mock 下把 28 个工具全部分发一遍。
契约（28 工具、输出字节、observation / history / intent 语义）完全不变。

## Observation 契约（P0-2，2026-11-29）

参考 `shenlan-ai/esp32-android-agent`：截图与动作必须绑定，避免「拿旧截图点错
位置」。`screenshot` 返回的 `observationId` 是 `host/observations.py` 签发的
一次性令牌，同时携带 `frameTime`（墙钟 ISO）、`observationTtlSeconds`
（默认 60）与 `observationStrict`。

**输入类工具**（`tap` / `longpress` / `swipe` / `type_text` / `paste_text` /
`press_key` / `press_button` / `scroll` / `path` / `circle` / `wake` /
`calibrate`）可带 `observation_id`。校验发生在**任何 BLE HID 报告发出之前**：
`screenshot` / `device_info` 是只读观察者，不需要绑定。

| 拒绝原因 | 判据 |
|---|---|
| `unknown` | id 从未签发、已被有界存储淘汰，或来自另一个 daemon |
| `expired` | 距签发超过 60 s（`ANDROID_AGENT_OBSERVATION_TTL`） |
| `consumed` | 上一次**成功**的输入已经消费该观察 |
| `superseded` | 之后又拍了一张新截图 |
| `resolution changed` | 视频源分辨率与截图时不同（读 `scrcpy.status()` 的内存值，不额外抓帧） |
| `strict mode` | `ANDROID_AGENT_OBSERVATION_STRICT=1` 时动作未带 id |

成功后观察立即失效，强制「截图 → 一个动作 → 新截图验证」；**动作失败不消费**，
可用同一 id 重试。默认宽松模式（不传 id 与旧版完全一致，既有工具 /
`intent_run` 回放 / 全部真机 smoke 不受影响），但外部 Agent 应主动传 id；`device_status`
会报告当前模式。`intent_run` 是显式批量编排，内部步骤跳过绑定校验。

实现：`host/observations.py`（纯状态与纯决策，可注入 `now` 做离线断言）、
`host/daemon.py::Runtime.call()`（S 级后由 `HANDLERS` 注册表统一分发，是否在
发 HID 报告前校验由 `ToolHandler.binds` 决定）。离线守卫
`scripts/p0-observation-probe.py`（38/38，含严格模式与 intent 回放兼容性）
与 `scripts/s-handlers-probe.py`（38/38，注册表完整性）。

## 能力协商与急停（P0-3，2026-11-29）

### `device_status`（本地，只读）

外部 Agent 在动手之前先问「这台设备会什么」。返回：

| 字段 | 内容 |
|---|---|
| `protocolVersion` / `serverName` / `serverVersion` | MCP 契约版本 |
| `transport` / `mock` | `ble`（默认）/ `plain` / `mock` |
| `link` | `link_status()` 全量（连接、重连次数、phase / diagnosis / 后台恢复状态、策略） |
| `video` | `video_status()` 全量（按需取帧模式、control-only 剪贴板通道、物理分辨率；无 ffmpeg / 帧数） |
| `observation` | `ObservationStore.status()`（TTL、严格模式、活跃观察） |
| `screen` / `calibration` | 物理像素、k、正式标定来源、分辨率不符提示 |
| `capabilities` | 工具数、设备/本地/输入工具白名单、允许按键与修饰键、按钮、双轴 scroll、笔画预算、文本/剪贴板策略、intent 单位与步数上限、观察 TTL、急停工具名 |

`capabilities` 由 `host/capabilities.py` 生成（纯函数）。`KEY_NAMES` /
`MODIFIERS` 与固件 `command.cpp` 的 `kKeyNames[]` / `pressCombo()` 同源，
`scripts/p0-status-probe.py` 用静态守卫比对，防止协商结果虚报。**该工具
不发任何板子命令、不碰 adb**（离线探针用 spy 断言命令数为 0）。

### `stop`（本地，急停）

可选参数 `reason`（短字符串）。执行三件事：

1. `observations.invalidate_all()` —— 所有活跃观察立即失效，任何基于旧截图的
   后续动作都会被 P0-2 拒绝；
2. 发固件命令 `reset` —— 固件执行 `holdUntil = 0` + `ble_hid_release_all()`，
   释放按住的鼠标键/按键、取消 `press_for` 定时按住。**只发 RELEASE 状态，
   不产生 press / click / key 事件**，因此急停本身绝不注入输入；
3. 返回 `stopped` / `reason` / `observationsInvalidated` / `hidRelease`
   （含 reply 或错误）/ `queue` 说明 / `linkKept` / `linkConnected`。

**不主动断开 BLE**：链路保持，Agent 可立即继续；真正的断连由 P0-8 负责
释放 HID 状态并清空固件命令队列。daemon 侧请求串行处理、没有待执行队列，
所以「清队列」在 host 侧是空操作，这一点在返回值里显式写明。若此刻链路
已断、`reset` 发不出去，急停仍返回成功并在 `hidRelease.error` 里说明，
因为 P0-8 的断连释放已经生效。

实现：`host/daemon.py::Runtime._device_status()` / `_stop()`、
`host/actions.py::Actions.emergency_release()`、`host/capabilities.py`。
离线守卫 `scripts/p0-status-probe.py`（40/40）。

## 配置文件

`ANDROID_AGENT_HOME`（默认：Windows `%APPDATA%/androidagent`；macOS / Linux `$XDG_CONFIG_HOME/androidagent` 或 `~/.config/androidagent`，与 `host/config.py::agent_home()` 一致）下：

```
history.jsonl      # 每次设备工具调用一行
intents.json       # 保存的任务配方
MEMORY.md          # 一行一条的用户记忆
calibration-*.json # Go daemon 侧的指针校准（与上游格式一致）
```
