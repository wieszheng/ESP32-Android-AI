# host/ — 电脑侧 Python 运行时（P1 + P1-enhanced）

单一 Python 包，取代原先的 TypeScript MCP server + Go daemon 两层。技术栈决策见根 `README.md`。

## 运行

```bash
pip install -r requirements.txt
python -m host                                      # MCP server over stdio，默认 transport=ble
ANDROID_AGENT_TRANSPORT=mock python -m host         # 离线契约自检
python scripts/p1-probe.py                           # 54/54 离线断言（含真实 stdio 往返）
python scripts/p1b-probe.py                          # 73/73 第一批增强断言
python scripts/p1c-probe.py                          # 56/56 第二批增强断言
python scripts/p0-89-probe.py                        # 81/81 固件断连安全/边界/2.x 迁移断言
python scripts/p1-smoke.py --transport plain --with-actions   # 真机无副作用 smoke
python scripts/p1-reconnect-smoke.py                 # 真机：杀 worker 后 daemon 自动重连
python scripts/scrcpy-smoke.py                       # 真机：低延迟取帧 + 中文剪贴板
```

`ANDROID_AGENT_TRANSPORT`：`ble`（默认，`...0010` 加密 CLI）/ `plain`（`...0000` 明文调试，无需 PAIR 窗口）/ `mock`（离线）。
`ANDROID_AGENT_HOME` 指定 `client_id.bin` / `pair_key.bin` / `history.jsonl` / `intents.json` / `MEMORY.md`
的位置，默认在 `%APPDATA%/androidagent`，**不在仓库内**（K 是长期密钥，绝不提交）。

低延迟取帧还需要两个外部二进制（不是 pip 包）：

- `adb`：`ANDROID_AGENT_ADB`，默认 `tools/platform-tools/adb.exe`。
- `scrcpy-server-v3.3.1`：`tools/scrcpy/scrcpy-server-v3.3.1`，需 `adb push` 到 `/data/local/tmp/scrcpy-server.jar`。
- `ffmpeg`：`tools/ffmpeg/ffmpeg.exe` 是静态单文件 **ffmpeg 9.0.2**（gyan.dev essentials build，取自 `imageio-ffmpeg` wheel），自带 H.264 解码 + MJPEG 编码，不依赖任何 DLL 或剪映安装目录。`find_ffmpeg()` 顺序为 `ANDROID_AGENT_FFMPEG` → `tools/ffmpeg/` → PATH → 已知安装目录，并用 `-version` 实跑校验（旧的 473 KB loader / 剪映目录依赖已移除）。

常用开关：`ANDROID_AGENT_SCRCPY=0` 关闭 scrcpy 回退到纯 screencap；`ANDROID_AGENT_SCRCPY_POWER_ON=1` 仅用于无头 bench（生产默认关，唤醒屏幕归 BLE HID `wake` 管）；`ANDROID_AGENT_BLE_ADDRESS` 在 Windows 把 HOGP 当系统鼠标、广播名变 `None` 时直接 pin 板子地址。

## 模块

| 模块 | 职责 | 关键来源 |
|---|---|---|
| `cli_client.py` | 上游 `esp32agent` 加密 CLI 协议（X25519→HKDF→AES-128-GCM，12B tag，C/B/V 三流）；`find_board()` 带 service UUID 兜底与地址 pin | P0-7 20/20 黄金向量 + 真机 12/12 |
| `config.py` | 唯一常量源：`k=2.03973` / `b=-0.877` / `Span{530,1166}` / `SPEED=2` / 屏幕 1080×2376 / scrcpy 与边界常量 | `docs/calibration.md` |
| `session.py` | `ReplyRouter` 命令/回复匹配；`BleSession` / `PlainSession` / `MockSession`；重连只 HELLO 不重新 PAIR | `docs/protocol.md` |
| `frame_source.py` | **scrcpy 最新帧优先**，`adb exec-out screencap -p` 回退；`hoveringPointers` 实时光标、黑屏/AOD 检测 | `scripts/calibrate.py` |
| `scrcpy.py` | scrcpy-server v3.3.1（`raw_stream=true` 裸 Annex-B H.264）+ ffmpeg 解码 + 最新帧缓存 + `SET_CLIPBOARD` | scrcpy v3.3.1 源码 + 真机 22/22 |
| `pointer.py` | Home-to-Target 换算（`d=k·N+b` 反解）、`aim` 二次修正，纯函数可离线断言 | `docs/calibration.md` |
| `actions.py` | 12 个设备工具 → 固件命令 DSL；`paste_text` 中文/Unicode；HOME/BACK/RECENTS 策略 | `docs/protocol.md`、`docs/p0-6-key-matrix.csv` |
| `validate.py` | P0-9 统一边界：有限数值、类型、clamp、控制字符、命令长度、key combo、intent step、密钥/验证码拒绝 | `docs/daemon-protocol.md` |
| `intents.py` | `intent_*` 写入端：原子写 `intents.json`、0-1000 屏幕单位 replay、导入导出 | — |
| `link_worker.py` | 全新 Python 子进程里跑真实 bleak/GATT 链路；K / client_id 只经 stdin，不落盘 | P0-7 WinRT abort 规避 |
| `resilience.py` | daemon 侧自动重连 facade：`REPLAY=False`，被中断的命令返回 `command NOT replayed -- retry` | — |
| `daemon.py` | MCP JSON-RPC 2.0 over stdio，**24 工具（12 设备 + 12 本地）**，stdout 只出 JSON-RPC | `docs/daemon-protocol.md`、`docs/agent-rules.md` |
| `__main__.py` | `python -m host` 入口 | — |

### 24 个工具

- **设备（12）**：`screenshot`、`tap`、`longpress`、`swipe`、`type_text`、`paste_text`、`press_key`、`press_button`、`scroll`、`device_info`、`calibrate`、`wake`。
- **本地（12）**：`history_show`、`intent_list`、`intent_show`、`intent_save`、`intent_delete`、`intent_run`、`intent_export`、`intent_import`、`link_status`、`video_status`、`memory_recall`、`memory_add`。

## 设计约束

- **adb 只读**：只取帧、读光标、传剪贴板数据；绝不 `adb shell input`。所有动作都是 ESP32 发出的 BLE HID 硬件事件，`paste_text` 的 `SET_CLIPBOARD` 也是 `paste=0` 的数据写入，粘贴由 BLE HID `Ctrl+V` 完成。
- **SPEED 必须 2**：`STEP=2` 线性区；SPEED≥10 进入 Android 指针加速区，k 会漂到 2.18~5.32。
- **RECENTS 是 Alt+Tab**，不是 Consumer Control；`key esc` 不是返回键。
- **熄屏先 wake**：`screenshot` 返回 `screenOff=true`（meanLuma<12）时先 `wake` 等 300 ms 再取帧；不要用音量键唤醒。
- **scrcpy 保持物理分辨率**：`max_size=0`。`pointer.py` 的标定基于物理像素，任何缩放都会让 tap 静默错位。
- **scrcpy `cleanup=false`**：v3.3.1 的 `cleanup=true` 会删除设备上的 jar，正是早期 `Aborted rc=134` / jar 莫名消失的根因之一。
- **断连不 replay**：命令被断连打断时无法判断板子是否已执行，daemon 重启链路但**不重发**，错误里明确写 `command NOT replayed -- retry`。固件侧也会清空断连链路上排队的命令（`command_on_disconnect()` + link generation）。
- **PAIR 窗口**：`ble` 模式首次连接需板子复位后 3 分钟内完成 PAIR；之后 K 落盘，重连只 HELLO。窗口过期时改用 `plain`，或复位板子重开窗口。
- **stdout 纯净**：JSON-RPC 只走 stdout，所有日志走 stderr；请求串行处理，保证截图一定跟在前面的 tap 之后。

## 验证状态

- `p1-probe.py` **54/54**、`p1b-probe.py` **73/73**、`p1c-probe.py` **56/56**、`p0-89-probe.py` **81/81** —— MCP 信封、24 工具、指针数学对齐 P0 标定、`build_request` 契约形状、真实 `python -m host` stdio 子进程往返、intent 原子写、自动重连策略、SET_CLIPBOARD 线格式、FrameSource 回退、固件断连/边界守卫，以及 espressif32 8.0.0 / NimBLE 2.6.0 迁移守卫。
- `p1-smoke.py --transport plain --with-actions` **真机 PASS** —— `device_info` 读到 `fw 0.1.0` / `diag sent=961`，`screenshot` 为 1080×2376 非 mock PNG，`calibrate` 实测 k=2.02067（Δ=0.019），`wake` / `press_button HOME` 正确映射到固件命令。
- `p1-reconnect-smoke.py` **10/10** —— 杀掉 worker 后 daemon 自动拉起全新子进程，worker PID 两次变化、`reconnects>=1`，daemon 本身不重启。
- `scrcpy-smoke.py` **22/22** —— 1080×2376 帧持续解码，`FrameSource.capture()` 命中 `scrcpy` 且 <150 ms，live 0.0 ms vs `screencap` 539.4 ms，`SET_CLIPBOARD` 写入中文后设备日志出现 `Device clipboard set`。
- smoke 时手机处于 `Dozing`，`screenshot` 正确返回 `screenOff=true`；随后 `wake` 使 `mLastWakeTime` 更新，屏幕点亮后按超时自动熄灭，闭环成立。
- 全量 P0 回归见 `docs/regression-2026-11-28.md`。

## 后续

- 固件已 `erase + upload` 真机验证（P0-8 / P0-9 / NimBLE 2.x 迁移），Android HID、双 central 与 worker 反复重连均通过；详见 `docs/regression-2026-11-28.md`。
- `unpair` 语义已拆分：固件新增 `unpair-cli`（只清 CLI 配对、保留 Android HOGP bond），`scripts/p0-7-cli.py` 改用它；原 `unpair` 仍为全清。
