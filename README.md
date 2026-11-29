# ESP32 Android AI Agent

> 一块 ESP32-WROOM-32E 当「手」（BLE HID 鼠标/键盘），电脑侧任意 AI Agent 当「脑」，scrcpy/ADB 当「眼」——不装任何手机 App，也不用 adb 注入动作。

派生自 [onehumanbeing/esp32-iphone-agent](https://github.com/onehumanbeing/esp32-iphone-agent)（MIT, **Copyright (c) 2026 Henry Yuan**）。上游的 `cli_proto.c/h`、`pace.c/h` 原样移植在 `firmware/src/portable/`；署名与许可证见 `firmware/LICENSE.upstream` / `firmware/NOTICE.upstream`。

**这是单一工程**：固件、电脑侧运行时、文档、取证脚本统一在一个仓库根下；电脑侧只用 **Python**（不装 Go、不用 Node/TypeScript）。

## 三条链路（蓝牙要不要连？）

| 链路 | 用途 | 蓝牙 | 说明 |
|---|---|---|---|
| Android ↔ 板子 (HOGP) | 送 BLE HID 鼠标/键盘动作 | **必须连** | Android 系统蓝牙配对，原生显示指针 |
| 电脑 ↔ 板子 (`...0010`) | 电脑侧 Agent 发加密命令 | **必须连**（第二个 central） | X25519 → HKDF-SHA256 → AES-128-GCM，刻意不做 OS 配对 |
| 电脑 ↔ 手机 (adb/scrcpy) | 取帧 / 写剪贴板数据 | 不需要 | 只取帧、只传剪贴板数据，**绝不注入输入** |

固件 `onConnect` 在连接数未满（`CONFIG_BT_NIMBLE_MAX_CONNECTIONS=3`）时重启广播，所以 **Android HID + 电脑 CLI 两个 central 可以同时在线**（P0-7 实测）。测试时保持蓝牙连接即可，不用断开；`ble: central connected` + `hid: subscribed` 就是 Android 的 HOGP 自动连上了。

**P0-8 断连安全**：`onDisconnect` 现在按 `conn_handle` 区分「谁走了」。电脑侧 worker 断连只重置应用层 CLI 会话，**不再清掉 Android 的 HID 订阅标志**；只有 Android HOGP 链路真的断开才释放按键/鼠标状态。修复前每次电脑侧重连都会让后续 HID 报告报 `Bluetooth HID report failed`。

## 目录

```
README.md              本文件
AGENTS.md              仓库工作约定 + 从代码看不出来的踩坑铁律（动手前先读）
docs/QUICKSTART.md     新机器 / 发给别人用：从零安装、平台支持级别、配对
pyproject.toml         依赖 / pytest / ruff 的唯一权威配置（requires-python>=3.10）
requirements.txt       Python 依赖的纯文本镜像
LICENSE / NOTICE       MIT + 上游 Henry Yuan 署名与第三方组件说明
CHANGELOG.md           发版历史（首个 tag v0.2.0）
firmware/              PlatformIO 工程（ESP32-WROOM-32E / Arduino / NimBLE）
  platformio.ini
  src/                 HOGP + 双 GATT service + 命令 DSL + 上游 portable 代码
  README.md            固件专属：接线烧录、命令速查、已知边界
  .pio/                工具链缓存（gitignore，约 2.9G，可重建）
host/                  单一 Python 电脑侧运行时（P1 + P1-enhanced）
  cli_client.py        esp32agent 加密 CLI 协议客户端（P0-7 已字节级验证）
  config.py            实测常量：k=2.03973 / Span{530,1166} / SPEED=2
  session.py           ble（加密 CLI）/ plain（明文）/ mock 三种会话
  frame_source.py      按需 adb exec-out screencap -p 取帧（无视频流）
  pointer.py           Home-to-Target 相对鼠标换算与 aim 二次修正
  actions.py           14 个设备工具 → 固件命令 DSL（含 paste_text / path / circle）
  validate.py          P0-9 统一边界校验（有限数值 / 控制字符 / 长度 / intent step）
  strokes.py           G 组笔画纯数学：像素折线 → press + N 条原子 move + release
  scrcpy.py            scrcpy-server v3.3.1 CONTROL-ONLY 剪贴板（SET_CLIPBOARD，无 ffmpeg）
  diagnostics.py       可操作错误分类：code/phase/retryable/action/hint + instructions
  intents.py           intent_* 写入端、原子落盘、0-1000 屏幕单位 replay
  link_worker.py       全新 Python 子进程里的真实 BLE 链路（绕开 WinRT abort）
  resilience.py        永久后台自愈（RECOVERY_FOREVER）；工具调用不等待 WinRT 冷却；被中断的命令不 replay
  calibration_health.py E8 标定漂移/过期/换机换分辨率告警（只读，基线存 AGENT_HOME）
  hogp_guard.py        E9 Windows HOGP 接管自动检测与中文处置建议
  observations.py      P0-2 截图→动作绑定（60 s TTL / 消费 / 作废 / 分辨率变化）
  capabilities.py      P0-3 能力协商纯数据（按键/修饰键与固件同源）
  daemon.py            MCP JSON-RPC 2.0 over stdio，28 工具（TOOLS + HANDLERS 注册表分发）
  link_guard.py        L1：串行化所有 CLI 写 + idle 探活 + 半开重试 + 连续失败阈值
  screen_source.py     L2：按需连续抓帧 + 64px 指纹环，稳态判定（帧差 / 超时如实标记）
  ui_hierarchy.py      L2：只读 uiautomator dump 取 bounds + mCurrentFocus 断言
  device_session.py    L3：观察→bounds→动作→稳态→证据断言→tool_retry 闭环
  task_runner.py       L4：目标驱动编排入口（--goal / --plan / --interactive）
  __main__.py          python -m host 入口
  README.md            模块说明、运行方式、验证状态
scripts/               P0 真机取证 + P1/E/G/P0/S 组离线守卫与真机 smoke（全部可复现）
  setup-tools.py       C 组：校验/下载 adb、scrcpy-server（ffmpeg 已非必需，报 skipped）
  doctor.py            C 组：一次性只读体检（含 opt-in 串口 / BLE 探针）
  s-handlers-probe.py  S 组：注册表完整性 + 协议层解耦 + 28 工具全量分发，38/38
  d-platform-probe.py  D 组：三平台 adb 解析 / 提示 / 取证脱敏静态守卫，42/42
  l1l4-probe.py        L 组：L1-L4 架构守卫 + mock 端到端目标，51/51
tests/test_probes.py   pytest 适配层：把全部离线 probe 包成 22 个用例
.github/workflows/ci.yml Ubuntu/Windows × Py 3.10/3.12 + macOS × Py 3.12 的 lint + 离线回归
docs/                  协议、P0 实测报告、清单、标定数据、上游协议原文、Agent 规则
tools/                 截图证据 p0-captures/、adb、scrcpy-server（多为 gitignore；无需 ffmpeg）
```

## 快速开始

```bash
pip install -r requirements.txt                              # bleak / cryptography / pyserial / Pillow
python -m host.cli_client --vectors docs/upstream-cli-vectors.json   # 20/20 上游黄金向量
python scripts/p1-probe.py                               # P1 离线契约自检，62/62
python scripts/p1b-probe.py                              # 第一批增强离线自检，73/73
python scripts/p1c-probe.py                              # 第二批增强离线自检，56/56
python scripts/p0-89-probe.py                            # 固件断连安全/边界/2.x 迁移离线自检，81/81
python scripts/e-probe.py                                # E 组离线守卫（E6/E7/E8/E9），84/84
python scripts/g-probe.py                                # G 组离线守卫（双轴 scroll + path/circle），130/130
python scripts/e9-hogp-check.py --offline                # E9 HOGP 诊断纯函数自检，11/11
python scripts/p0-observation-probe.py                   # P0-2 observation 契约，38/38
python scripts/p0-status-probe.py                        # P0-3 device_status / stop，40/40
python scripts/s-handlers-probe.py                       # S 级注册表 / 协议层解耦守卫，38/38
python scripts/d-platform-probe.py                      # D 级三平台守卫，42/42
python scripts/l1l4-probe.py                            # L1-L4 架构守卫 + mock 端到端，51/51
python scripts/mcp-degraded-probe.py                     # 离线存活 + 握手路径 / stdin 卫生守卫，12/12
python -m pytest -q                                      # 22 项适配：一把跑完全部离线 probe
python -m ruff check .                                   # 全项目 lint
python -m host                                           # 启动 MCP server（默认 ble 加密通道）

# 需要真机（手机 + 板子 + adb）
python scripts/p0-7-cli.py                               # 真机 PAIR→HELLO→DATA，12/12 PASS
python scripts/p1-smoke.py --transport plain --with-actions   # 真机无副作用 smoke
python scripts/p1-reconnect-smoke.py                     # 杀 worker 后 daemon 自动重连，10/10
python scripts/mcp-client-smoke.py --live-loop            # 当前按需取帧契约的真机验收
# （LEGACY，勿用于当前运行时）python scripts/scrcpy-smoke.py  # 旧 H.264/ffmpeg 视频流协议记录
python scripts/p0-6-wake.py                              # 熄屏 wake 复测
python scripts/calibrate.py --quick --out /tmp/calibration-check.csv   # 链路自检（不覆盖正式标定）
python -m host.calibration_health                        # E8 真机标定健康（只读；--record 写基线）
python scripts/e6-tools-smoke.py                         # E6 真机工具端到端（intent/中文长文本/多行/video），56/56
python scripts/e7-link-stress.py --rounds 3              # E7 真机断连压力（3 轮重连 + bond 保持），32/32
python scripts/e9-hogp-check.py --transport ble          # E9 真机只读 GATT 诊断
python scripts/g-stroke-smoke.py --transport ble        # G 组真机双轴 scroll + path/circle，29/29
python scripts/g-stroke-smoke.py --capture /tmp/g       #  附前后截图（指针位置叠加层可见轨迹）

cd firmware
python -m platformio run                                  # espressif32 8.0.0 / NimBLE 2.6.0，RAM 12.4% / Flash 50.4%
python -m platformio run -t upload                        # Windows COM7；macOS /dev/cu.usbserial-*；Linux /dev/ttyUSB*
```

> Windows 两个坑：① CP210x 打开串口**之前**必须设 `s.dtr=False; s.rts=False`，否则板子复位、BLE 断链；② Windows 把 HOGP 设备接管为系统蓝牙鼠标后会只返回缓存的标准服务，先在蓝牙设置里「忘记」该设备，板子重新广播，`bleak` 才能看到 `0011/0012/0013`（**E9 已能自动检测并给出中文处置建议**：`python scripts/e9-hogp-check.py --transport ble`）。详见 `docs/p0-findings.md`。
>
> **macOS / Linux**：串口名（`/dev/cu.usbserial-*` / `/dev/ttyUSB*`）、蓝牙权限与 HOGP 处置都不同；CoreBluetooth / BlueZ 没有 WinRT 的 `UNCACHED` 绕过，`doctor.py` 与 `hogp_guard.py` 会按平台给中文建议。完整平台说明见 `docs/QUICKSTART.md`。
>
> **测试顺序坑（归因已修正）**：`p0-7-cli.py` 里的 `board.reset()` 只是 RTS 硬复位、物理断链；真正让 Android **不会自动重连**的是紧随其后的 `board.cmd("unpair")` → 固件 `ble_unpair()` = `cli_session_forget_all()` + `NimBLEDevice::deleteAllBonds()`（底层 `ble_store_clear()`），**把 Android 的 HOGP bond 一并清掉**。手机侧配对记录还在但板子不认，所以必须**手动连回**。判据：`adb shell dumpsys input | grep "ESP32 Agent"` 应看到 Mouse + Keyboard。跑 `keys` / `wake` / `calibrate` 前先确认它已恢复。完整回归记录见 `docs/regression-2026-11-28.md`。

## 工程基座与开发（2026-11-29，P0-1）

`pyproject.toml` 是依赖与工具配置的唯一权威（`requires-python>=3.10`、上界锁定、`dev` extra）；`requirements.txt` 保留为纯文本镜像。根 `LICENSE` / `NOTICE` 补齐 MIT 与上游 Henry Yuan 署名，`CHANGELOG.md` + 首个 tag `v0.2.0` 记录发版历史。**`AGENTS.md` 是仓库内的工作约定与踩坑铁律**（串口 DTR/RTS、`unpair-cli`、plain 通道换行、Windows 行尾、笔画逐边、WinRT 冷启动、MCP stdio 两端 UTF-8 等），在本仓库动手前先读一遍；会话记忆只是辅助。

```bash
python -m pip install -e ".[dev]"          # 运行依赖 + pytest / ruff
python -m pytest -q                        # 20 项适配：把全部离线 probe 包成 pytest 用例
python -m ruff check .                     # 全项目 lint（E4/E7/E9/F）
python scripts/setup-tools.py --check      # 校验 adb / scrcpy-server（ffmpeg 报 skipped），默认离线只读
python scripts/setup-tools.py --download   # 可选：下载 platform-tools + 90 KB scrcpy server
python scripts/setup-tools.py --offline --json   # CI 自检：缺二进制不判失败
python scripts/doctor.py                   # 一次性只读体检：adb/HID/bond/分辨率/密钥
python scripts/doctor.py --serial COM7 --ble    # 追加串口与 BLE 广播（默认不碰串口）
python scripts/doctor.py --serial /dev/cu.usbserial-0001 --ble   # macOS 串口名（Linux 多为 /dev/ttyUSB*）
python scripts/doctor.py --offline --json      # CI 本地自检
```

`doctor.py` **绝不发 `adb shell input`**（所有输入只经 BLE HID），串口探针遵循 CP210x 铁律（`open()` 前 `dtr=False; rts=False`）。`.github/workflows/ci.yml` 在 Ubuntu/Windows × Py 3.10/3.12 与 macOS × Py 3.12 上跑 lint + 全量离线回归；**macOS 只覆盖离线套件**，真机 BLE 双 central 未实测（见 `docs/QUICKSTART.md`）。真机 smoke 仍需手工执行（见上节）。新机器从零上手也看 `docs/QUICKSTART.md`：**两个**必需外部二进制（`adb` / `scrcpy-server`）都在 `.gitignore` 里，clone 后要自己装；**ffmpeg 已不是运行时依赖**。

## P0 实测状态（OPPO Find X7 Ultra / PHY110 / ColorOS 16 / Android 16）

| 项 | 结果 |
|---|---|
| P0-1~P0-4 | BLE HID 相对鼠标、归零、加速曲线、scrcpy 取帧链路 ✅ |
| 标定 | `pixelsPerHidUnit=2.038`（R²=0.999986）、`STEP=2`、`Span{530,1166}` |
| P0-6 按键 | homescreen / back / recents / volup / voldn / menu / mute / playpause 全部 PASS |
| `wake` | 零位移报告被 Linux `hid-input` 丢弃 → 改 `REL_X +1/-1` 净零双报告，熄屏 ~235 ms 唤醒 ✅ |
| P0-7 加密 CLI | 上游向量 20/20 + 真机 12/12 PASS，配对存 NVS，断连重连只 HELLO ✅ |
| P0-8 断连安全 | 按 `conn_handle` 区分 HID 订阅者与 CLI central；断连时清空待执行命令队列、取消定时按住 ✅ **已烧录并真机验证** |
| P0-9 边界确认 | host `validate.py` + 固件严格数值解析 / 报告数上限 / 控制字符拒绝 / CLI 明文缓冲上界 ✅ **已烧录并真机验证** |

详见 `docs/p0-findings.md`、`docs/p0-checklist.md` 与各 `docs/*.json` 机器可读结果。

## 技术栈决策

电脑侧**只用 Python**：`bleak`（BLE 加密 CLI）、`cryptography`（X25519 / AES-128-GCM）、`adb` + `scrcpy` + `Pillow`（取帧）、`pyserial`（串口调试）已覆盖全链路，且所有 P0 取证脚本都是 Python。上游 Go daemon（66 个 `.go`，为 iOS / AirPlay / USB HID / Wi-Fi 设计）与 TypeScript MCP 骨架在 Android 场景复用价值低，已从主结构移除；移植决策与全部实测坑保留在 `docs/PORTING.md`，Agent 操作规则在 `docs/agent-rules.md`，历史契约在 `docs/daemon-protocol.md`。

历史代码可从 git 恢复：`git show 16ec0b7:esp32-android-agent/src/tools.ts`、`git ls-tree -r f5a343f esp32-android-agent/daemon/`。

## P1 已实现（纯 Python host 运行时）

`python -m host` 启动 MCP server over stdio，暴露 **28 个工具（14 设备 + 14 本地）**，契约见 `docs/daemon-protocol.md`、Agent 策略见 `docs/agent-rules.md`。**这是唯一对外入口，脑在外部 MCP Agent**；host 只提供「眼 + 手 + 稳定执行面」。

**接入 MCP client**：在 `~/.workbuddy/mcp.json` 注册（写好后需在连接器管理页点「Trust」才会激活）：

```json
{
  "mcpServers": {
    "androidagent": {
      "command": "<Python 解释器绝对路径>",
      "args": ["-m", "host"],
      "cwd": "<项目根目录绝对路径>"
    }
  }
}
```

`command` **不要写裸 `python`**：MCP client 进程的 PATH 未必指向装了
`bleak` 的那个解释器（本机系统 Python 3.12 就没有），写绝对路径最稳。
客户端在连接失败后会给条目写 `"disabled": true`，修好后需手动去掉再
重新 Trust。板子离线时 server 仍降级存活（`connected=false` + 真实原因，
后台自动重连），不会再把连接整个关掉。

**握手与设备初始化解耦**：server 启动后 `initialize` / `tools/list` 毫秒级返回，
BLE 链路、scrcpy 与标定在 `Runtime.boot()` 后台任务里完成；外部 Agent 用
`device_status.startup.ready` 或 `link_status` 判断硬件是否就绪，**不要 sleep
固定秒数、也不要等某条日志**。板子离线时 `link_status` 如实报
`phase=initializing / connected=false`，device 工具给出明确错误，server 不关连接。

默认走 `ble` 加密通道（可用环境变量 `ANDROID_AGENT_TRANSPORT=mock|plain|ble` 切换）。接入验收用真·MCP client 走完整 stdio 握手，不是 in-process RPC，且**子进程一拉起就发 `initialize`**（真实 client 时序）：

```bash
python scripts/mcp-client-smoke.py --transport mock                    # 26/26 离线
python scripts/mcp-client-smoke.py --config ~/.workbuddy/mcp.json --transport ble --live-loop
```


- **链路**：`ble`（默认，`...0010` 加密 CLI，首次 PAIR 后 K 落盘、重连只 HELLO）/ `plain`（`...0000` 明文调试）/ `mock`（离线）。
- **眼睛（按需稳态取帧）**：常驻 H.264/ffmpeg 视频流已移除。`screenshot` 主动抓一小串 `adb exec-out screencap -p`（~0.5 s/帧，跑在线程池里不卡 stdio），用 64px 灰度指纹判断 UI 是否静止，只在稳态后返回最后一帧，并附 `stable` / `stabilityReason` / `meanFrameDelta` / `frameSamples` / `settledSeconds` 证据；`stable=false` 时外部 Agent 不得动作。首个 `screenshot` 就是主路径，不再有解码器冷启动回退。物理 1080×2376 像素与标定坐标严格对齐。`video_status` 现只报按需取帧模式 + control-only 剪贴板通道。
- **手**：Home-to-Target 相对鼠标，`d=2.03973N−0.877`、`Span{530,1166}`、`SPEED=2`；按键策略严格按 `docs/p0-6-key-matrix.csv`（RECENTS 是 Alt+Tab）。
- **中文输入**：`paste_text` 用 scrcpy control channel 的 `SET_CLIPBOARD`（type 9，`paste=0`，**只写剪贴板数据**）把 UTF-8 文本送进手机，再由 BLE HID 发 `Ctrl+V` 完成粘贴。`type_text` 仍只走 ASCII HID 键盘。adb/scrcpy **全程不注入输入事件**。
- **断连自动重连（永久后台自愈）**：真实 BLE 链路放进全新 Python 子进程（WinRT 同进程重连会 `ERROR_OPERATION_ABORTED`），daemon 检测到断连自动拉起新 worker；`RECOVERY_FOREVER` 后台循环带 capped backoff 持续重试到连上，**不再有 `reconnect exhausted` 永久放弃**。ACL 冷却 / WinRT 冷启动只在后台支付，**工具调用立即返回可操作错误、绝不干等**；`link_status` 报告 `phase` / `recoveryActive` / `nextRetryS` / `diagnosis`，板子离线时 MCP 连接始终可用。被中断的设备命令**不自动 replay**（无法判断板子是否已执行，避免双点击），返回 `command NOT replayed -- retry`。
- **`intent_*` 写入端**：`intent_save` / `intent_delete` / `intent_run` / `intent_export` / `intent_import`，原子写 `intents.json`，步骤用 0-1000 屏幕单位、保存时即校验。
- **P0-9 边界**：`host/validate.py` 统一拒绝 NaN/Inf、控制字符、命令注入、超长文本、非法 intent step，并在发往固件前做最终长度/控制字符检查。
- **E 组真机覆盖（2026-11-28）**：`paste_text` 支持中文长文本与**多行**（剪贴板是二进制长度前缀消息，LF/TAB/CR 合法；`type_text` 仍严格拒绝所有控制字符）；`intent_*` / `video_status` 有真机端到端 smoke；断连压力 3 轮 + bond 长期保持；标定漂移/过期/换机换分辨率自动告警；Windows HOGP 接管自动检测并给出「忘记设备 / 独立 dongle」建议。
- **G 组上游对齐（2026-11-29，纯 host 侧、未重新烧录）**：`scroll` 补齐**横向 AC Pan**（`amount` 纵向 wheel lines + `pan` 横向，各 −127…127；固件 `scroll V H` 一直是双参数，只是 host 写死 H=0）；新增 `path` / `circle` 连续笔画工具，把像素折线 / 圆离散成 `press` + N 条原子 `move` + `release`。上游 iOS Actor 的 `path` / `circle` 只存在于 App 层、固件命令表里没有，故在电脑侧做同样的翻译；`host/strokes.py` 负责几何与固件报告预算（单 move ≤1200 报告 / |dx,dy| ≤4096，长边自动拆分且整数端点守恒），`press` / `release` 在 `try/finally` 里配对。两者也都能作为 `intent` step 保存与 replay。

### P0 三步（2026-11-29，纯 host 侧 + 工程基座，未重新烧录）

对照 `shenlan-ai/esp32-android-agent` 的差距分析，按性价比先做三步，**都不碰固件、不用重新烧录**：

1. **工程基座**：`pyproject.toml`（`>=3.10`、锁上界、`dev` extra、pytest/ruff 配置、`androidagent` 入口）、`LICENSE` / `NOTICE`（MIT + Henry Yuan 署名）、`CHANGELOG.md`、首个 tag `v0.2.0`、`tests/test_probes.py`（当时 14 项，现 20 项 pytest 适配）、`.github/workflows/ci.yml`（Ubuntu/Windows × Py 3.10/3.12 + macOS × Py 3.12，仅离线），并补完 C 组 `scripts/setup-tools.py`（校验/下载 adb / scrcpy-server / ffmpeg）与 `scripts/doctor.py`（只读体检，opt-in 串口 / BLE 探针）。
2. **observation 契约**：`screenshot` 返回 `observationId` + 帧时间/TTL/尺寸；12 个输入工具可带 `observation_id`，过期（60 s）/ 已消费 / 被新截图取代 / 分辨率变化 / 未知 id 一律在 HID 报告发出前拒绝；成功输入消费观察，失败不消费。默认宽松兼容旧调用，`ANDROID_AGENT_OBSERVATION_STRICT=1` 开严格模式；`intent_run` 内部回放跳过绑定。见 `docs/daemon-protocol.md`「Observation 契约」。
3. **能力协商 + 急停**：新增本地工具 `device_status`（协议/版本/transport、link / video / observation 状态、标定与屏幕快照、`capabilities` 白名单与全部预算）与 `stop`（作废全部观察 + 固件 `reset` 释放按住的 HID 键/按钮，只发 RELEASE、不注入输入、链路保持）。`host/capabilities.py` 的允许按键/修饰键与固件 `command.cpp` 同源，由 `p0-status-probe.py` 静态比对。

**真机验证（ble 加密 CLI）**：`ready transport=ble tools=28`、`device_status` `connected=true` / `toolCount=28`、`link_status` `connected=true`、`stop` 发 `reset` 收到板子回复（`released=true`、`error=null`、`linkConnected=true`）。手机 adb 当时不在线（无线拒绝、USB 未接），依赖手机的 `e6` / `g-stroke` smoke 本轮未重跑；`e9 --transport ble` 的 GATT 发现撞 WinRT 瞬时抖动超时（E9 已给中文建议，与本次纯 host 改动无关）；`doctor --serial COM7` 只读探针返回 `1 info => ok {"fw":"0.1.0","board":"esp32-wroom32e"}`。

### 架构 S 级（2026-11-29，纯 host 侧、零契约变化）

三步零风险收敛，**不改固件、不重新烧录、28 工具契约一字不变**：

1. **S-1 注册表化**：`Runtime.call` 的 5 个特殊短路 + 14 分支 `if/elif` 和 `_local_call` 分发器合并为 `HANDLERS`（`ToolHandler` 四字段：`fn` / `kind` / `binds` / `content`）。`DEVICE_TOOLS` / `LOCAL_TOOLS` / `INPUT_TOOLS` / `ASYNC_LOCAL_TOOLS` 与 `observation_id` schema 注入**全部从 HANDLERS 派生**，加工具从改 4~5 处变成只改 `TOOLS` + `HANDLERS` 两处；observation 校验 / 消费、history、intent 回放语义保持。
2. **S-2 协议层解耦**：`screenshot` 的 text+image content 组装移到 `format_tool_content()`，`MCPServer.handle` 不再认识任何业务工具名，图片结果由注册表 `content="image"` 标记。
3. **S-3 `AGENTS.md`**：把串口 DTR/RTS、`unpair-cli`、plain 通道换行、Windows 行尾、笔画逐边、WinRT 冷启动、MCP stdio 两端 UTF-8 等铁律从会话记忆搬进仓库，随代码分发。

`scripts/s-handlers-probe.py`（38/38）静态断言注册表完整性与协议层解耦，并在 mock 下把 28 个工具全部分发一遍；`pytest -q` 16 → **17 项**，正常与 cp1252 两种 locale 均 17/17。

### D 级：跨平台收口与分发准备（2026-11-29，纯 host 侧 + 文档）

面向「把仓库发给别人用」，**不改语言、不动固件、28 工具契约不变**：

1. **D-1 运行时路径收口**：`host/config.py` 的 `ADB` 从写死 `adb.exe` 改为 `resolve_adb()`（显式覆盖 → 本平台 `tools/platform-tools/adb[.exe]` → PATH），修掉 macOS / Linux 上取帧与 `screencap` 回退同时失效的硬阻塞；`setup-tools.py` / `hogp_guard.py` / `doctor.py` 的安装提示、HOGP 处置与串口示例按三平台分派（CoreBluetooth 蓝牙授权与 Terminal.app、BlueZ 权限、UUID 地址）。Windows 行为逐字节不变。
2. **D-0 平台声明**：`pyproject.toml` 加 macOS classifier，CI 新增 `macos-latest` × Py 3.12（**只跑离线套件**，真机双 central 仍标实验性），新增 `docs/QUICKSTART.md`（从零安装、三个外部二进制、配对、平台支持级别）。
3. **分发卫生**：取证 JSON 里的本机绝对路径改为仓库相对路径，回归报告里的无线 adb 内网地址脱敏；`docs/daemon-protocol.md` 的 `AGENT_HOME` 默认路径与代码对齐。

离线守卫 `scripts/d-platform-probe.py`（42/42）断言四支 adb 解析、三平台提示、E9 分类器不变与分发卫生；`pytest -q` **18/18**（正常 + cp1252）。

### 架构 L1-L4（2026-11-29 首次真机任务后，纯 host 侧、零契约变化）

首次真机「打开抖音搜索漂白」没跑通，但**底层链路全绿**（BLE 冷启动、28 工具、
tap 落点 2.86 px、observation TTL 拒绝、断连自动重连）。问题在 host 侧没有
「观察 → 决策 → 动作 → 断言」闭环：动作后固定 sleep 0.18 s 就截图（抓到动画
中间帧）、坐标靠看图目测、工具 `ok` 当成 UI 已响应、每步手搓 JSON 走文件桥、
且一次 3 s 的 `ping` 超时就把整条 BLE 链路拆掉重建。四层一起补，
**不改固件、不重新烧录、28 工具契约一字不变、adb 仍只读**：

| 层 | 模块 | 做了什么 |
|---|---|---|
| L1 | `host/link_guard.py` | 一把锁串行化所有 CLI 写（含探活），只在真 idle 探活、半开重试、连续 3 轮失败才判断链 |
| L2 | `host/screen_source.py` / `host/ui_hierarchy.py` | scrcpy 连续帧指纹环 + 稳态判定；只读 `uiautomator dump` 拿精确 bounds 与 `mCurrentFocus`，禁止目测坐标 |
| L3 | `host/device_session.py` | 动作前刷新观察 → bounds 取点 → 发动作 → 稳态 → 证据断言 → 自动 `tool_retry()` |
| L4 | `host/task_runner.py` | 目标驱动编排入口，**不是新 MCP 工具**；一次冷启动跑完整个目标 |

```bash
python -m host.task_runner --goal "打开抖音搜索漂白"       # 内置目标，mock 下 5/5 步通过
python -m host.task_runner --plan docs/task-plan-douyin.json
python -m host.task_runner --interactive                  # 一行指令一行结果，无文件桥
```

`done_when` 让里程碑目标达成即跳过兜底步（文件夹 / 翻页）；`expect` 断言
focus / node / stable，**工具返回 ok 不等于 UI 响应**。stdio 读写两端都改为
显式 UTF-8 字节，cp1252 下中文 selector 不再静默乱码。守卫
`scripts/l1l4-probe.py` **45/45**（含 mock 端到端目标），
`pytest -q` 18 → **20/20**（正常 + cp1252）。
**真机复测仍未做**：ColorOS 无抽屉桌面的 selector 要按实际 UI 树调整。

### 全量回归（2026-11-29 L 级后）

| 检查 | 结果 |
|---|---|
| `python -m ruff check .` / `py_compile` | 全绿 |
| `python -m pytest -q`（22 项适配，正常 + cp1252） | **22/22 · 全绿** |
| 全部离线 probe（含 `l1l4-probe.py` 51/51、`mcp-client-smoke.py` 26/26、`mcp-degraded-probe.py` 12/12） | 全部通过 |
| `python -m host.task_runner --goal` （mock 端到端） | **5/5 步 · ok=true · 1.09 s** |
| 上游 CLI 黄金向量 | **20/20** |

### 全量回归（2026-11-29 D 级后，历史快照）
| `p1-probe.py` / `p1b-probe.py` / `p1c-probe.py` / `p0-89-probe.py` | **62/62 · 73/73 · 56/56 · 81/81** |
| `p0-observation-probe.py` / `p0-status-probe.py` / `s-handlers-probe.py` / `d-platform-probe.py` | **38/38 · 40/40 · 38/38 · 42/42** |
| `setup-tools.py --check` / `doctor.py --offline --json` | 本地自检 PASS（三项外部二进制齐全） |
| 真机 `ble`：`device_status` / `stop` | **PASS**：28 工具、`connected=true`、`reset` 收到板子回复 `released=true`、链路保持 |
| `e-probe.py` / `g-probe.py` / `e9-hogp-check.py --offline` | **84/84 · 130/130 · 11/11** |
| 上游 CLI 黄金向量 | **20/20** |
| `p1-smoke.py --transport plain --with-actions` | 真机 PASS（`fw 0.1.0`、1080×2376 非 mock PNG、k 实测 2.02067） |
| `p1-reconnect-smoke.py` | **10/10**，worker PID 两次变化、`reconnects>=1`，daemon 不重启 |
| `scrcpy-smoke.py` | **22/22**，live 0.0 ms / screencap 539.4 ms、中文剪贴板 `Device clipboard set` |
| `e6-tools-smoke.py` | 真机 **56/56**：中文短/长文本、多行、emoji、`intent_*` 全流程、`video_status`、`history_show` |
| `e7-link-stress.py --rounds 3` | 真机 **32/32**：3 轮 kill worker 全部自动恢复、bond 与 HID 保持、观测到 `peers=2` |
| `e9-hogp-check.py --transport ble` | 真机 GATT 完整（20 个服务/特征），`takeover=false` |
| `python -m host.calibration_health` | 真机 PHY110 / 1080×2376，基线落 `calibration-meta.json`，`recalibrate=false` |
| `g-stroke-smoke.py --transport ble` | 真机 **29/29**：双轴 scroll（含 pan 边界/clamp/默认 0）、`path` 3 点 2 段、`circle` 36/8 段、非法参数拒绝、intent dry-run、history 记录、HID 与 bond 全程保持；前后截图可见指针位置叠加层 `dX: -400.2` 与鼠标轨迹 |
| `firmware/ python -m platformio run` | **SUCCESS**（espressif32 8.0.0 / core 3.3.12 / NimBLE 2.6.0 / GCC 14.2 / esptool 5.4.0），RAM 12.4% / Flash 50.4%（660,084 B），`-Wall` 零警告 |

模块细节与运行方式见 `host/README.md`。

## 当前状态（2026-11-28 已真机验证）

- **固件已 `erase + upload` 并全量真机验证**：P0-8 / P0-9 / IDF 5.5 迁移全部在板子上跑通；Android 重新配对后 Mouse+Keyboard 正常，`peers: 2` 双 central 稳定；keys 7/7、wake 355 ms、`calibrate.py --quick`、scrcpy-smoke 22/22 全 PASS。`erase` 清 bond 需手动重配，**只 `upload` 不 `erase` 则 Android 自动重连**。
- **依赖为最新版**：`espressif32 8.0.0` / Arduino-ESP32 core 3.3.12 / IDF 5.5.x / GCC 14.2 / NimBLE-Arduino 2.6.0（原 6.13.0 / 2.0.17 / IDF 4.4 / GCC 8.4 / 1.4.3）。2.x 破坏性 API 适配清单见 `docs/PORTING.md` §10；编译零警告。
- **Windows 需保持 `LongPathsEnabled=1`**：8.0.0 的 `framework-arduinoespressif32-esp32-libs` 含 72 条绝对长度 >260 的 `espressif__esp_matter` 头文件路径，2026-11-28 评估后**决定保留 1**（改回 0 会导致编译/头文件访问失败）。
- **ffmpeg 已固化**：`tools/ffmpeg/ffmpeg.exe` 为静态单文件 ffmpeg 9.0.2（H.264 解码 + MJPEG 编码），不再依赖剪映安装目录。
- **`unpair` 语义已拆分**：新增 `unpair-cli` 只清 CLI 配对、保留 Android HOGP bond；`scripts/p0-7-cli.py` 改用它，跑完回归 Android 自动重连、无需手动重新配对。原 `unpair` 仍为「清所有 bond + CLI 配对」，保持上游语义。
- **E 组已完成（2026-11-28 真机验证）**：E6 工具端到端 56/56、E7 断连压力 32/32、E8 标定健康（漂移/过期/换机换分辨率告警，基线存 `AGENT_HOME`（Windows `%APPDATA%\androidagent`、macOS/Linux `~/.config/androidagent`）下的 `calibration-meta.json`，**不覆盖** `docs/calibration-*`）、E9 HOGP 接管自动检测（真机 GATT 完整、无误报）；离线守卫 `e-probe.py` 84/84。E7 的 `--screen-cycle` / `--dual-drop` 需人工配合熄屏/关蓝牙，脚本与判据已备好。
- **G 组已完成（2026-11-29 真机验证）**：只改电脑侧 Python，**没有动固件、没有重新烧录**，`unpair` 语义 / bond / CLI 密钥 / 双 central 全程保持。`scroll` 双轴、`path` / `circle` 连续笔画、`intent` step 与 `history` 全通；离线 `g-probe.py` 130/130、真机 `g-stroke-smoke.py` 29/29。真机前后截图（临时目录，不入库）里开发者「指针位置」叠加层记录了 `dX: -400.2` 与蓝色鼠标轨迹线。

- **P0 三步已完成（2026-11-29）**：工程基座（pyproject / LICENSE / NOTICE / CHANGELOG / tag `v0.2.0` / pytest / ruff / CI / C 组 `setup-tools.py` + `doctor.py`）、observation 截图-动作绑定契约、`device_status` 能力协商 + `stop` 急停。工具数 **26 → 28（14 设备 + 14 本地）**，全部只改电脑侧 Python，**没有动固件、没有重新烧录**；当时离线 `pytest -q` 14/14、ruff 全绿，真机 ble 的 `device_status` / `stop` PASS。
- **架构 S 级已完成（2026-11-29）**：`Runtime.call` 注册表化、`screenshot` content 组装移出协议层、`AGENTS.md` 铁律入仓。28 工具契约与全部离线 / 真机语义不变；新增 `s-handlers-probe.py` 38/38，`pytest -q` 当时 **17/17**（正常 + cp1252；D 级后 18/18）。仍待做：E7 `--screen-cycle` / `--dual-drop` 人工配合段、P0-7 完整 verdict（WinRT 抖动）、手机在线时补跑 e6 / g-stroke 真机 smoke；A/B 级架构属产品决策，待确认再做。
- **D 级已完成（2026-11-29）**：macOS / Linux 的 `adb` 路径硬阻塞修复、三平台提示分派、`pyproject` macOS classifier、CI `macos-latest` 离线 job、`docs/QUICKSTART.md`、取证文件脱敏。新增 `d-platform-probe.py` 42/42，`pytest -q` 17 → **18/18**。**macOS 真机 BLE 双 central 仍未实测**，对外只标实验性；D-2（ffmpeg 自动安装、18 MiB 截图证据移仓、预编译固件）待拍板。

## 已知边界

FLAG_SECURE 页面黑屏（GPU 级限制）、相对鼠标需标定、小目标用多次逼近、HID 键盘仅 ASCII（中文/多行走 `paste_text` 剪贴板方案）。禁用粘贴的 App（密码框、主屏）会收到剪贴板 DATA 但 `Ctrl+V` 不插入文本，属预期；`type_text` 仍 ASCII-only。

**笔画边界**：`path` 最多 20 点、`circle` 8–48 段（默认 36）；单条笔画最多 64 条 `move` 命令 / 6000 个 HID 报告，超长路径会被拒绝而不是静默截断；坐标被夹到物理屏幕内（超出屏幕的圆会被裁到边界）；每条多边形边必须独立成一条 `move`（固件把一条 move 走成直线，合并会把圆退化成弦）；按住左键期间若 BLE 断连，固件 P0-8 会释放所有按键。精度依赖正式标定 `k=2.038`，`--quick` 的自检值不可用于画准。详见 `firmware/README.md`、`docs/regression-2026-11-28.md`。

## 许可证与署名

派生自 **ESP32 iPhone Agent by Henry Yuan**（MIT）。按上游 `AGENTS.md` / `NOTICE` 要求保留 `Copyright (c) 2026 Henry Yuan`，并在 README、演示与公开帖子中署名本项目来源。根 `LICENSE`（双版权行）、`NOTICE`（上游出处与第三方组件说明）与 `firmware/LICENSE.upstream` / `firmware/NOTICE.upstream`（上游原文）共同满足该要求；发版历史见 `CHANGELOG.md`，首个 tag 为 `v0.2.0`。
