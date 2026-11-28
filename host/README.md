# host/ — 电脑侧 Python 运行时（P1 已实现）

单一 Python 包，取代原先的 TypeScript MCP server + Go daemon 两层。技术栈决策见根 `README.md`。

## 运行

```bash
pip install -r requirements.txt
python -m host                                      # MCP server over stdio，默认 transport=ble
ANDROID_AGENT_TRANSPORT=mock python -m host        # 离线契约自检
python scripts/p1-probe.py                          # 52/52 离线断言（含真实 stdio 往返）
python scripts/p1-smoke.py --transport plain --with-actions   # 真机无副作用 smoke
```

`ANDROID_AGENT_TRANSPORT`：`ble`（默认，`...0010` 加密 CLI）/ `plain`（`...0000` 明文调试，无需 PAIR 窗口）/ `mock`（离线）。
`ANDROID_AGENT_HOME` 指定 `client_id.bin` / `pair_key.bin` / `history.jsonl` / `intents.json` / `MEMORY.md`
的位置，默认在 `%APPDATA%/androidagent`，**不在仓库内**（K 是长期密钥，绝不提交）。

## 模块

| 模块 | 职责 | 关键来源 |
|---|---|---|
| `cli_client.py` | 上游 `esp32agent` 加密 CLI 协议（X25519→HKDF→AES-128-GCM，12B tag，C/B/V 三流） | P0-7 20/20 黄金向量 + 真机 12/12 |
| `config.py` | 唯一常量源：`k=2.03973` / `b=-0.877` / `Span{530,1166}` / `SPEED=2` / 屏幕 1080×2376 | `docs/calibration.md` |
| `session.py` | `ReplyRouter` 命令/回复匹配；`BleSession` / `PlainSession` / `MockSession`；重连只 HELLO 不重新 PAIR | `docs/protocol.md` |
| `frame_source.py` | `adb exec-out screencap -p` 只读取帧、`hoveringPointers` 实时光标、黑屏/AOD 检测 | `scripts/calibrate.py` |
| `pointer.py` | Home-to-Target 换算（`d=k·N+b` 反解）、`aim` 二次修正，纯函数可离线断言 | `docs/calibration.md` |
| `actions.py` | 11 个设备工具 → 固件命令 DSL；HOME/BACK/RECENTS/VOLUP/VOLDN 策略 | `docs/protocol.md`、`docs/p0-6-key-matrix.csv` |
| `daemon.py` | MCP JSON-RPC 2.0 over stdio，16 工具（11 设备 + 5 本地），stdout 只出 JSON-RPC | `docs/daemon-protocol.md`、`docs/agent-rules.md` |
| `__main__.py` | `python -m host` 入口 | — |

## 设计约束

- **adb 只读**：只取帧、读光标；绝不 `adb shell input`。所有动作都是 ESP32 发出的 BLE HID 硬件事件。
- **SPEED 必须 2**：`STEP=2` 线性区；SPEED≥10 进入 Android 指针加速区，k 会漂到 2.18~5.32。
- **RECENTS 是 Alt+Tab**，不是 Consumer Control；`key esc` 不是返回键。
- **熄屏先 wake**：`screenshot` 返回 `screenOff=true`（meanLuma<12）时先 `wake` 等 300 ms 再取帧；不要用音量键唤醒。
- **PAIR 窗口**：`ble` 模式首次连接需板子复位后 3 分钟内完成 PAIR；之后 K 落盘，重连只 HELLO。窗口过期时改用 `plain`，或复位板子重开窗口。
- **stdout 纯净**：JSON-RPC 只走 stdout，所有日志走 stderr；请求串行处理，保证截图一定跟在前面的 tap 之后。

## 验证状态

- `scripts/p1-probe.py`：**52/52 PASS** —— MCP 信封、16 工具、11 个设备工具、5 个本地工具、指针数学对齐 P0 标定、`build_request` 契约形状、真实 `python -m host` stdio 子进程往返。
- `scripts/p1-smoke.py --transport plain --with-actions`：**真机 PASS** —— `device_info` 读到 `fw 0.1.0` / `diag sent=961`，`screenshot` 为 1080×2376 非 mock PNG，`calibrate` 实测 k=2.02067（Δ=0.019），`wake` / `press_button HOME` 正确映射到固件命令。
- smoke 时手机处于 `Dozing`，`screenshot` 正确返回 `screenOff=true`；随后 `wake` 使 `mLastWakeTime` 更新，屏幕点亮后按超时自动熄灭，闭环成立。
- 全量 P0 回归见 `docs/regression-2026-11-28.md`。

## 尚未实现

- scrcpy 低延迟取帧（当前 `screencap` 回退）、中文输入。
- 断连自动重连：`ReplyRouter.broken` 目前要求重启 daemon（WinRT 同进程重连会 `ERROR_OPERATION_ABORTED`）。
- `intent_*` 的写入端（目前只有读取/列表）。
