# host/ — 电脑侧 Python 运行时

单一 Python 包，取代原先的 TypeScript MCP server + Go daemon 两层。技术栈决策见根 `README.md`。

## 现状

- `cli_client.py`：上游 `esp32agent` 加密 CLI 协议的 Python 实现（X25519 → HKDF-SHA256 → AES-128-GCM，12 字节 tag，C/B/V 三流）。
  - 上游黄金向量 20/20 字节级断言：`python -m host.cli_client --vectors docs/upstream-cli-vectors.json`
  - 真机端到端（PAIR / HELLO / DATA / 6 条加密命令 / 未知客户端拒绝 / 断连重连只 HELLO）12/12 PASS：`python scripts/p0-7-cli.py`，结果 `docs/p0-7-cli.json`
  - 重连跑在全新 Python 进程以避开 WinRT `ERROR_OPERATION_ABORTED`；K/client_id 只经 stdin、不落盘。

## P1 待实现（本轮只做目录整理，未写实现）

| 模块 | 职责 |
|---|---|
| `daemon.py` | MCP server over stdio（JSON-RPC 2.0），暴露 screenshot / tap / swipe / type / press / wake / calibrate |
| `frame_source.py` | scrcpy 或 `adb exec-out screencap -p` 取帧，等待画面 settled |
| `actions.py` | 动作 → 固件命令 DSL，走 `...0010` 加密通道（或 `...0000` 明文调试） |
| `pointer.py` | Home-to-Target 归零 + `pixelsPerHidUnit=2.038` 落点拟合，`Span{530,1166}` |
| `session.py` | 复用 `cli_client` 的 PAIR/HELLO；断连重连只 HELLO，不重新配对 |

参考：契约 `docs/daemon-protocol.md`、Agent 操作策略 `docs/agent-rules.md`、实测参数 `docs/calibration.md`、全部真机坑 `docs/p0-findings.md` 与 `docs/PORTING.md`。
