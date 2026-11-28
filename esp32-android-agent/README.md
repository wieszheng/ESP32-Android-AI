# esp32-android-agent

> 让**任意电脑侧 AI Agent**（Claude Code / Codex / OpenX 内置 Agent / 任何 MCP client）通过一块 ESP32-S3 操作真实 Android 手机。板子只当「手」，电脑接管「眼」与「脑」。

派生自 [ESP32 iPhone Agent (Manina AI) by Henry Yuan](https://github.com/onehumanbeing/esp32-iphone-agent)，按 Android + 电脑侧 Agent 的场景重新裁剪。当前是 **Phase 0 可运行骨架**：TypeScript MCP server 已完整实现并可离线验证；Go daemon 与固件是保留原样的上游基线，改造点写在各自的 `PORTING.md`。

## 为什么这样设计

| | iOS 原版 | 本项目 |
|---|---|---|
| 眼睛 | AirPlay → ESP32 转发 H.264 → 手机 App 解码 | **scrcpy / ADB → 电脑直接取帧**（35–70 ms） |
| 大脑 | 手机 App 内跑 planner/actor 循环 | **电脑侧任意 Agent**（MCP） |
| 手 | USB HID 相对鼠标 + AssistiveTouch 指针 | **BLE HID 蓝牙鼠标键盘**，Android 原生显示指针，无需辅助功能 |
| 手机端 | 需装 TestFlight App、四步配置 | **不装任何 App**；只需蓝牙配对 + USB 调试 |
| 固件 | AirPlay receiver + Wi-Fi video + UDP 重传 + GOP/IDR 管理 | **全部删除**，只剩 HOGP + 加密 CLI 服务 |
| ADB | 不使用 | **只取帧，不注入动作**（HID 是硬件级输入，规避 App 的注入检测） |

## 架构

```
Agent (Claude Code / Codex / OpenX)  ←→  MCP server (src/, TypeScript, stdio)
                                          │ 一行 JSON 请求 / 一行 JSON 响应
                                          ↓ TCP 127.0.0.1:27201 (或 unix socket)
                                     Go daemon (daemon/)
                                       ├─ FrameSource: scrcpy H.264 → 截图
                                       ├─ Pointer: 归零 / 校准 / 落点拟合
                                       └─ BLE CLI 服务 0010 (X25519 + AES-GCM)
                                          │ BLE 命令                    ▲ adb 视频
                                          ↓                            │
                                     ESP32-S3 ──BLE HID──▶ Android 真机
                                  (HOGP 鼠标/键盘/消费键)      (蓝牙配对, 原生指针)
```

## 目录

| 路径 | 状态 | 说明 |
|---|---|---|
| `src/` | ✅ 新写、可运行 | MCP server、daemon client、tools 契约、local tools、离线 mock |
| `SKILL.md` | ✅ 新写 | Android 版 agent loop，直接给 Claude Code / Codex 用 |
| `daemon/` | 🔧 上游基线 | 原 `cli/` 82 文件；改造清单见 `daemon/PORTING.md` |
| `firmware/` | 🔧 上游基线 | 原 `hardware/hid_bridge/` 95 文件；裁剪清单见 `firmware/PORTING.md` |
| `docs/` | ✅ 新写 | TS ↔ Go 协议、P0 真机验证清单；`upstream/` 是原版 BLE/CLI 协议参考 |
| `scripts/` | ✅ 新写 | MCP 契约探针、adb 硬件探针 |

## 快速开始

### 1. 离线验证 MCP 契约（不需要板子和手机）

```bash
npm install
npm run build
npm run probe
```

探针会以 `mock` 模式启动 server，依次发 `initialize` / `tools/list` / `tools/call(screenshot)` / `tap` / `device_info` / `memory_add` / `memory_recall` / `history_show`，并校验返回的 PNG 是合法图片。mock 会生成一张模拟 Android 界面的 PNG，动作会改变画面，因此能完整验证「截图 → 动作 → 再截图」闭环。

### 2. 接到任意 MCP client

```json
{
  "mcpServers": {
    "androidagent": {
      "command": "node",
      "args": ["C:/abs/path/esp32-android-agent/dist/index.js"],
      "env": { "ANDROID_AGENT_TRANSPORT": "mock" }
    }
  }
}
```

把 `mock` 换成 `tcp` 即对接真实 Go daemon。Claude Code 也可直接加载 `SKILL.md` 获得 loop 规则。OpenX 集成时建议在 Electron 主进程 spawn `dist/index.js`，`ai-agent-panel.tsx` 负责设备选择、run 回放与 confirm 门 UI。

### 3. 真机

先按 `docs/p0-hardware-checklist.md` 完成 P0（刷 BLE HID 固件、Android 蓝牙配对、`getevent -i` 确认是相对鼠标、测鼠标加速曲线），再启动 daemon 与 scrcpy。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `ANDROID_AGENT_TRANSPORT` | `tcp` | `tcp` / `unix` / `mock`；Windows 用 `tcp` |
| `ANDROID_AGENT_HOST` / `ANDROID_AGENT_PORT` | `127.0.0.1` / `27201` | Go daemon 监听地址 |
| `ANDROID_AGENT_SOCKET` | — | `unix` 模式下的 socket 路径 |
| `ANDROID_AGENT_DEVICE` | — | 多块板子时指定 board id |
| `ANDROID_AGENT_HOME` | 系统配置目录 | history / intents / `MEMORY.md` 存放位置 |

## MCP tools

**设备类**（转发给 Go daemon，保持 esp32agent 契约）：`screenshot`、`tap`、`longpress`、`swipe`、`type_text`、`press_key`、`press_button`、`device_info`；**Android 扩展**：`scroll`、`calibrate`、`wake`，`press_button` 支持 `HOME / BACK / RECENTS / APP_SWITCH`。按键映射依据 `../esp32-wroom32e-agent/docs/p0-6-key-matrix.csv`（真机实测）：RECENTS 走 Alt+Tab 而非 Consumer，`key esc` 不是返回键。`wake` 走 `REL_X +1/-1` 净零双报告唤醒熄屏（ColorOS 16 实测约 235 ms，**零位移报告与音量键都不能唤醒**），见 `../esp32-wroom32e-agent/docs/p0-findings.md` 的 wake 节。

**本地类**（不走 daemon）：`history_show`、`intent_list`、`intent_show`、`memory_recall`、`memory_add`。数据存在本机配置目录，格式对齐上游 CLI。

## 路线图

- **P0** 硬件验证：BLE HID 配对、`getevent` 设备类型、鼠标加速曲线与归零校准 → `docs/p0-hardware-checklist.md`
- **P1** Go daemon 加 TCP 监听，视频源换成 scrcpy（先用 `screencap` 跑通闭环）→ `daemon/PORTING.md` §1–2
- **P2** 相对鼠标动作层落地：`pointer.go` 常量重调、落点回注、`scroll` / 系统按键分支
- **P3** 端到端：Claude Code 加载 `SKILL.md` 完成一个真实任务
- **P4** 中文输入（拼音候选 / 剪贴板）、intent replay、trace 导出与离线评测
- **P5** 接入 OpenX `ai-agent-panel.tsx`：设备选择、逐步回放、危险动作 confirm 门

## 已知限制

- **FLAG_SECURE 页面黑屏**（银行、支付、DRM 视频）：Android GPU 级限制，无通用免 root 解法，产品设计需明确边界。
- HID 键盘只有 ASCII；中文输入在 P4。
- 相对鼠标需要校准，坐标是近似值；小目标用 `aim: true`。
- 板子在 BLE HID 模式下需独立供电；USB 调试仅用于取帧。
- `daemon/` 与 `firmware/` 目前是**未经 Android 化改造的上游基线**，不能直接编译出可用固件。

## 许可证与署名

`daemon/`、`firmware/`、`docs/upstream/` 派生自 **ESP32 iPhone Agent by Henry Yuan**（MIT）。`LICENSE.upstream` 与 `NOTICE.upstream` 已保留。按上游 `AGENTS.md` / `NOTICE` 要求：**任何派生项目必须保留 MIT 版权声明 `Copyright (c) 2026 Henry Yuan`，并在 README、演示和公开帖子中署名本项目来源**。`src/` 与文档为本仓库新写，同样以 MIT 发布。
