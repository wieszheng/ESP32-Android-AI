# ESP32 Android AI Agent

> 一块 ESP32-WROOM-32E 当「手」（BLE HID 鼠标/键盘），电脑侧任意 AI Agent 当「脑」，scrcpy/ADB 当「眼」——不装任何手机 App，也不用 adb 注入动作。

派生自 [onehumanbeing/esp32-iphone-agent](https://github.com/onehumanbeing/esp32-iphone-agent)（MIT, **Copyright (c) 2026 Henry Yuan**）。上游的 `cli_proto.c/h`、`pace.c/h` 原样移植在 `firmware/src/portable/`；署名与许可证见 `firmware/LICENSE.upstream` / `firmware/NOTICE.upstream`。

**这是单一工程**：固件、电脑侧运行时、文档、取证脚本统一在一个仓库根下；电脑侧只用 **Python**（不装 Go、不用 Node/TypeScript）。

## 三条链路（蓝牙要不要连？）

| 链路 | 用途 | 蓝牙 | 说明 |
|---|---|---|---|
| Android ↔ 板子 (HOGP) | 送 BLE HID 鼠标/键盘动作 | **必须连** | Android 系统蓝牙配对，原生显示指针 |
| 电脑 ↔ 板子 (`...0010`) | 电脑侧 Agent 发加密命令 | **必须连**（第二个 central） | X25519 → HKDF-SHA256 → AES-128-GCM，刻意不做 OS 配对 |
| 电脑 ↔ 手机 (adb/scrcpy) | 取帧 / 截图 | 不需要 | 只取帧，**绝不注入输入** |

固件 `onConnect` 在连接数未满（`CONFIG_BT_NIMBLE_MAX_CONNECTIONS=3`）时重启广播，所以 **Android HID + 电脑 CLI 两个 central 可以同时在线**（P0-7 实测）。测试时保持蓝牙连接即可，不用断开；`ble: central connected` + `hid: subscribed by conn 0` 就是 Android 的 HOGP 自动连上了。

## 目录

```
README.md              本文件
requirements.txt       Python 依赖（host + P0 取证脚本）
firmware/              PlatformIO 工程（ESP32-WROOM-32E / Arduino / NimBLE）
  platformio.ini
  src/                 HOGP + 双 GATT service + 命令 DSL + 上游 portable 代码
  README.md            固件专属：接线烧录、命令速查、已知边界
  .pio/                工具链缓存（gitignore，约 2.9G，可重建）
host/                  单一 Python 电脑侧运行时（P1 已实现）
  cli_client.py        esp32agent 加密 CLI 协议客户端（P0-7 已字节级验证）
  config.py            实测常量：k=2.03973 / Span{530,1166} / SPEED=2
  session.py           ble（加密 CLI）/ plain（明文）/ mock 三种会话
  frame_source.py      adb 只读取帧 + hoveringPointers 光标 + 黑屏检测
  pointer.py           Home-to-Target 相对鼠标换算与 aim 二次修正
  actions.py           11 个设备工具 → 固件命令 DSL
  daemon.py            MCP JSON-RPC 2.0 over stdio，16 工具
  __main__.py          python -m host 入口
  README.md            模块说明、运行方式、验证状态
scripts/               P0 真机取证脚本（adb / 串口 / bleak，全部可复现）
docs/                  协议、P0 实测报告、清单、标定数据、上游协议原文、Agent 规则
tools/                 截图证据 p0-captures/ 与下载的 adb（platform-tools/ 为 gitignore）
```

## 快速开始

```bash
pip install -r requirements.txt                              # bleak / cryptography / pyserial / Pillow
python -m host.cli_client --vectors docs/upstream-cli-vectors.json   # 20/20 上游黄金向量
python scripts/p0-7-cli.py                                   # 真机 PAIR→HELLO→DATA→断连重连，12/12 PASS
python scripts/p0-6-wake.py                                  # 熄屏 wake 复测
python scripts/calibrate.py --quick --out /tmp/calibration-check.csv   # 链路自检（不覆盖正式标定）
python scripts/p1-probe.py                               # P1 离线契约自检，52/52
python scripts/p1-smoke.py --transport plain --with-actions  # P1 真机无副作用 smoke
python -m host                                           # 启动 MCP server（默认 ble 加密通道）

cd firmware
pio run                                                      # RAM 12.3% / Flash 50.2%
pio run -t upload                                            # COM7
```

> Windows 两个坑：① CP210x 打开串口**之前**必须设 `s.dtr=False; s.rts=False`，否则板子复位、BLE 断链；② Windows 把 HOGP 设备接管为系统蓝牙鼠标后会只返回缓存的标准服务，先在蓝牙设置里「忘记」该设备，板子重新广播，`bleak` 才能看到 `0011/0012/0013`。详见 `docs/p0-findings.md`。
>
> **测试顺序坑**：`p0-7-cli.py` 会硬复位板子，Android HOGP 随之短暂掉线（自动重连有分钟级延迟）。跑 `keys` / `wake` / `calibrate` 前先确认 `adb shell dumpsys input | grep "ESP32 Agent"` 能看到设备。完整回归记录见 `docs/regression-2026-11-28.md`。

## P0 实测状态（OPPO Find X7 Ultra / PHY110 / ColorOS 16 / Android 16）

| 项 | 结果 |
|---|---|
| P0-1~P0-4 | BLE HID 相对鼠标、归零、加速曲线、scrcpy 取帧链路 ✅ |
| 标定 | `pixelsPerHidUnit=2.038`（R²=0.999986）、`STEP=2`、`Span{530,1166}` |
| P0-6 按键 | homescreen / back / recents / volup / voldn / menu / mute / playpause 全部 PASS |
| `wake` | 零位移报告被 Linux `hid-input` 丢弃 → 改 `REL_X +1/-1` 净零双报告，熄屏 ~235 ms 唤醒 ✅ |
| P0-7 加密 CLI | 上游向量 20/20 + 真机 12/12 PASS，配对存 NVS，断连重连只 HELLO ✅ |

详见 `docs/p0-findings.md`、`docs/p0-checklist.md` 与各 `docs/*.json` 机器可读结果。剩余：P0-8 断连安全、P0-9 边界确认。

## 技术栈决策

电脑侧**只用 Python**：`bleak`（BLE 加密 CLI）、`cryptography`（X25519 / AES-128-GCM）、`adb` + `scrcpy` + `Pillow`（取帧）、`pyserial`（串口调试）已覆盖全链路，且所有 P0 取证脚本都是 Python。上游 Go daemon（66 个 `.go`，为 iOS / AirPlay / USB HID / Wi-Fi 设计）与 TypeScript MCP 骨架在 Android 场景复用价值低，已从主结构移除；移植决策与全部实测坑保留在 `docs/PORTING.md`，Agent 操作规则在 `docs/agent-rules.md`，历史契约在 `docs/daemon-protocol.md`。

历史代码可从 git 恢复：`git show 16ec0b7:esp32-android-agent/src/tools.ts`、`git ls-tree -r f5a343f esp32-android-agent/daemon/`。

## P1 已实现（纯 Python host 运行时）

`python -m host` 启动 MCP server over stdio，暴露 16 个工具（11 设备 + 5 本地），
契约见 `docs/daemon-protocol.md`、Agent 策略见 `docs/agent-rules.md`。

- **链路**：`ble`（默认，`...0010` 加密 CLI，首次 PAIR 后 K 落盘、重连只 HELLO）/
  `plain`（`...0000` 明文调试，无需 PAIR 窗口）/ `mock`（离线）。
- **眼睛**：`adb exec-out screencap -p` 只读取帧，`dumpsys input` 读实时光标；
  adb 绝不注入输入。黑屏/AOD 时 `screenshot` 返回 `screenOff=true`，Agent 先 `wake`。
- **手**：Home-to-Target 相对鼠标，`d=2.03973N−0.877`、`Span{530,1166}`、
  `SPEED=2`；按键策略严格按 `docs/p0-6-key-matrix.csv`（RECENTS 是 Alt+Tab）。
- **验证**：`scripts/p1-probe.py` 离线 **52/52 PASS**（含真实 stdio 子进程往返）；
  `scripts/p1-smoke.py --transport plain --with-actions` **真机 PASS**（读到
  `fw 0.1.0` / `diag sent=961`、1080×2376 非 mock PNG、k 实测 2.02067）。

模块细节与运行方式见 `host/README.md`。尚未实现：scrcpy 低延迟取帧、中文输入、
断连自动重连（目前 `link broken` 需重启 daemon）、`intent_*` 写入端。

## 已知边界

FLAG_SECURE 页面黑屏（GPU 级限制）、HID 键盘仅 ASCII、相对鼠标需标定、小目标用多次逼近。详见 `firmware/README.md`。

## 许可证与署名

派生自 **ESP32 iPhone Agent by Henry Yuan**（MIT）。按上游 `AGENTS.md` / `NOTICE` 要求保留 `Copyright (c) 2026 Henry Yuan`，并在 README、演示与公开帖子中署名本项目来源。
