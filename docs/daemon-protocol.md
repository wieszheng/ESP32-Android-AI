# MCP server ↔ daemon 协议

> **状态（2026-11-28）**：P1 已改为单一 Python 运行时（`host/daemon.py` over stdio），
> 不再有独立的 TCP/Go daemon 进程。本文的 **Request / Response 形状与 MCP 层约定
> 继续有效**（`host/daemon.py` 的 `build_request()` 保留同一契约，`scripts/p1-probe.py`
> 对此做断言）；文中提到的 `tcp` / `unix` 传输与 Go `server.go` 改造属历史背景。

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

## Response（Go `daemon.Response`）

```json
{"status":"ok","data":{...}}
{"status":"error","error":"..."}
```

`screenshot` 的 `data` 形如：

```json
{"format":"png","data":"<base64, 无 data: 前缀>","width":1080,"height":2400}
```

MCP `tools/call(screenshot)` 会把它转成 `{type:"image", data, mimeType}` + 一行尺寸说明；其余工具把 `data` 序列化成 text content。动作类响应建议带 `changed` 与 `landed`，供 Agent 下一轮自校正。

## 命令映射

| MCP tool | `cmd` | 备注 |
|---|---|---|
| `screenshot` | `screenshot` | `format: "png"` |
| `tap` | `tap` | `pts:[x,y]`, `count`, `aim` |
| `longpress` | `longpress` | `pts:[x,y]`, `ms` |
| `swipe` | `swipe` | `pts:[x1,y1,x2,y2]` |
| `type_text` | `text` | `text` |
| `press_key` | `keys` | `text` |
| `press_button` | `button` | `text`: HOME / BACK / RECENTS / APP_SWITCH |
| `scroll` | `scroll` | **[daemon 扩展]** `pts:[x,y]`, `text=<amount>` |
| `device_info` | `info` | 需精简字段（见 PORTING.md §3） |
| `calibrate` | `calibrate` | 复用上游实现 |

**本地工具**（`history_show` / `intent_list` / `intent_show` / `memory_recall` / `memory_add`）不产生 Request，由 TypeScript 进程直接读写配置目录。

## MCP 层

- 传输：stdio 上的 JSON-RPC 2.0，一行一消息；**stdout 只输出 JSON-RPC，日志全部走 stderr**。
- 方法：`initialize`（`protocolVersion: "2025-06-18"`）、`ping`、`tools/list`、`tools/call`、`resources/list`、`prompts/list`、`logging/setLevel`。
- 无 `id` 的通知（如 `notifications/initialized`）不回复。
- 请求按到达顺序串行处理，保证「截图一定跟在它前面的 tap 之后」。
- `tools/call` 的错误以 `result.isError = true` 返回，不用 JSON-RPC error。

## 配置文件

`ANDROID_AGENT_HOME`（默认：Windows `%APPDATA%/androidagent`、macOS `~/Library/Application Support/androidagent`、Linux `$XDG_CONFIG_HOME/androidagent`）下：

```
history.jsonl      # 每次设备工具调用一行
intents.json       # 保存的任务配方
MEMORY.md          # 一行一条的用户记忆
calibration-*.json # Go daemon 侧的指针校准（与上游格式一致）
```
