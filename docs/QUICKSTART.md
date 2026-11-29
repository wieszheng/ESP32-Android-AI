# 从零开始（新机器 / 发给别人用）

> 这份文档给**刚拿到仓库、还没有任何环境**的人看。
> 已装好环境、只想跑验证：看 `README.md` 的「全量回归」和 `AGENTS.md` §4。
> 开发铁律（串口、配对、编码、笔画）以仓库内 `AGENTS.md` 为准。

## 0. 先理解三条链路

ESP32-WROOM-32E 是「手」（BLE HID 鼠标 / 键盘），电脑侧 Python 进程是「脑」，
adb / scrcpy 只是「眼」：

| 链路 | 用途 |
|---|---|
| Android 手机 ↔ 板子 | 蓝牙 HOGP，板子被手机认成鼠标 + 键盘 |
| 电脑 ↔ 板子 | `...0010` 加密 CLI（第二条 BLE central），下发动作命令 |
| 电脑 ↔ 手机 | USB adb：只取帧、只读诊断、写剪贴板**数据** |

**红线：adb 绝不注入输入动作。** 所有 tap / swipe / key / 笔画都走 BLE HID 报告；
中文输入是「剪贴板数据 + BLE HID `Ctrl+V`」，不是 `adb shell input text`。

需要准备：一块已烧录本项目固件的 ESP32-WROOM-32E、USB 线、一台开了 USB 调试的
Android 手机、一台 Windows 10/11 / macOS / Linux 电脑、Python >= 3.10。

## 1. 平台支持级别（先看这个）

| 平台 | 离线回归 | 取帧 | 真机 BLE 双 central |
|---|---|---|---|
| Windows 10/11 | CI 全绿 | 真机验证 | 真机验证（唯一完整验证平台） |
| macOS | CI 全绿（离线） | 需自行装 adb / ffmpeg | **实验性，未实测** |
| Linux | CI 全绿（离线） | 需自行装 adb / ffmpeg | **未实测** |

macOS 的四点额外说明：

- bleak 走 CoreBluetooth。在「系统设置 → 隐私与安全性 → 蓝牙」给终端 / Python
  授权，并**从 Terminal.app 启动脚本**；从 IDE / agent 派生的 shell 可能因缺
  `NSBluetoothAlwaysUsageDescription` 直接崩溃。
- 系统也可能把板子接管成蓝牙鼠标（HOGP）。macOS 没有 Windows 的
  `BluetoothCacheMode.UNCACHED` 绕过；必要时用独立 USB BLE dongle 给电脑侧 CLI，
  内置适配器留给 Android HOGP。诊断见 `scripts/e9-hogp-check.py`。
- CoreBluetooth 的设备地址是 **UUID 而非 MAC**，`ANDROID_AGENT_BLE_ADDRESS`
  要填 bleak 扫描出来的 UUID。
- 串口是 `/dev/cu.usbserial-*`（Linux 多为 `/dev/ttyUSB*`），不是 `COM7`。
  CP210x 打开串口前必须先把 DTR / RTS 置低，否则板子会复位、BLE 断链。

## 2. 安装电脑侧

```bash
git clone https://github.com/wieszheng/ESP32-Android-AI.git
cd ESP32-Android-AI
python -m venv .venv
# Windows:  .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
python -m pip install -e ".[dev]"
```

`pyproject.toml` 是依赖的唯一权威；`requirements.txt` 只是纯文本镜像。
`python -m host` 是给 MCP 客户端用的 **stdio server**，不是交互式命令行。

## 3. 装两个外部二进制（都不在仓库里）

`tools/platform-tools/`、`tools/scrcpy/` 被 `.gitignore` 排除，clone 下来是空的，
必须自己装：

```bash
python scripts/setup-tools.py --check       # 只读，先看缺什么
python scripts/setup-tools.py --download    # 自动装 platform-tools + 90 KB scrcpy-server
```

> **ffmpeg 已不是运行时依赖（2026-11-29 重构）**。常驻 H.264 视频流被移除，
> 截图改为按需 `adb exec-out screencap -p` + 稳态采样；scrcpy-server 只用作
> CONTROL-ONLY 剪贴板通道（`video=false audio=false control=true`）。
> `setup-tools.py --check` 会把 ffmpeg 报为 `skipped / not required`，
> 不需要安装，装了也不会被用到。详见 `AGENTS.md` §9。

`adb` 的解析顺序：`ANDROID_AGENT_ADB` → 本平台的
`tools/platform-tools/adb[.exe]` → PATH 里的 `adb`。用系统包管理器装的 adb 会被
自动找到，不需要手工改配置（D-1）。

## 4. 烧录固件（板子还是空的时候）

见 `firmware/README.md`：

```bash
cd firmware
pio run -t upload --upload-port <端口>
```

- **只 upload 不 erase** 会保留 Android 的 HOGP bond，上电后自动重连。
- `pio run -t erase` 会清 bond，手机必须手动重新配对 `ESP32 Agent XXXX`。
- Windows 需保留 `LongPathsEnabled=1`；IDE 后台进程会独占 `.pio/packages.lock`，
  CLI 卡住时先关 IDE。

## 5. 配对

1. 板子供电，手机蓝牙设置里配对 `ESP32 Agent XXXX`。
   判据：`adb shell dumpsys input | grep "ESP32 Agent"` 应同时看到 Mouse 和 Keyboard。
2. 电脑侧首次连接会在 **180 s PAIR 窗口**内生成 `client_id.bin` / `pair_key.bin`，
   落在 `AGENT_HOME`，**不入库、不要手工复制**。
3. Windows 若曾把板子接管为系统蓝牙鼠标，先在「设置 → 蓝牙」里「忘记此设备」
   让板子重新广播；详细诊断见 `scripts/e9-hogp-check.py`。

`AGENT_HOME` 默认位置：Windows `%APPDATA%\androidagent`；macOS / Linux
`$XDG_CONFIG_HOME/androidagent` 或 `~/.config/androidagent`。可用
`ANDROID_AGENT_HOME` 覆盖。

## 6. 跑起来

```bash
python scripts/doctor.py                                  # 只读体检（不碰串口）
python scripts/doctor.py --serial COM7                    # Windows 串口探针（opt-in）
python scripts/doctor.py --serial /dev/cu.usbserial-0001   # macOS 串口探针
python -m host                                            # MCP over stdio，28 工具
```

新机器上先跑离线自检，确认 Python 侧没问题再连设备：

```bash
python -m pytest -q                 # 20 项，把全部离线 probe 一把跑完
python scripts/p1-probe.py          # 62/62
python scripts/d-platform-probe.py # 42/42，三平台路径 / 提示守卫
```

## 7. 常见坑速查

- 屏幕黑 / AOD：先调 `wake`（BLE HID 净零双报告），`power_on` 生产默认关。
- 中文 / 多行输入用 `paste_text`；`type_text` 严格 ASCII-only。
- 密码框等禁用粘贴的 App 会收到剪贴板数据但 `Ctrl+V` 不插入，属预期。
- 指针漂移先 `calibrate`；`--quick` 只是链路自检值，不能覆盖 `docs/calibration-*`。
- 急停用 `stop`：只发 RELEASE、不注入输入、保持 BLE 链路；真实断连由固件 P0-8 兜底。
- 完整铁律 `AGENTS.md`，协议 `docs/daemon-protocol.md`，Agent 策略 `docs/agent-rules.md`。
