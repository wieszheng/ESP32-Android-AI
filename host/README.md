# host/ — 电脑侧 Python 运行时（P1 + P1-enhanced）

单一 Python 包，取代原先的 TypeScript MCP server + Go daemon 两层。技术栈决策见根 `README.md`。

## 运行

```bash
pip install -r requirements.txt
python -m host                                      # MCP server over stdio，默认 transport=ble
ANDROID_AGENT_TRANSPORT=mock python -m host         # 离线契约自检
python scripts/p1-probe.py                           # 62/62 离线断言（含真实 stdio 往返 + 28 工具）
python scripts/p1b-probe.py                          # 73/73 第一批增强断言
python scripts/p1c-probe.py                          # 56/56 第二批增强断言
python scripts/p0-89-probe.py                        # 81/81 固件断连安全/边界/2.x 迁移断言
python scripts/e-probe.py                            # 84/84 E 组离线守卫（E6/E7/E8/E9）
python scripts/g-probe.py                            # 130/130 G 组离线守卫（双轴 scroll + path/circle）
python scripts/p1-smoke.py --transport plain --with-actions   # 真机无副作用 smoke
python scripts/p1-reconnect-smoke.py                 # 真机：杀 worker 后 daemon 自动重连
python scripts/scrcpy-smoke.py                       # 真机：低延迟取帧 + 中文剪贴板
python scripts/e6-tools-smoke.py                     # 真机：intent_*/中文长文本/多行/video_status，56/56
python scripts/e7-link-stress.py --rounds 3          # 真机：断连压力 3 轮 + bond 保持，32/32
python scripts/e9-hogp-check.py --offline            # E9 诊断纯函数自检，11/11
python scripts/e9-hogp-check.py --transport ble      # 真机只读 GATT/HOGP 诊断
python -m host.calibration_health                    # E8 真机标定健康（只读）
python scripts/g-stroke-smoke.py --transport ble     # 真机：双轴 scroll + path/circle 笔画，29/29
python scripts/g-stroke-smoke.py --transport mock    # 离线契约（不连真机），25/25
python scripts/p0-observation-probe.py               # P0-2 observation 契约，38/38
python scripts/p0-status-probe.py                    # P0-3 device_status / stop，40/40
python scripts/s-handlers-probe.py                   # S 级注册表 / 协议层解耦守卫，38/38
python -m pytest -q                                  # 20 项适配：一把跑完全部离线 probe
python -m ruff check .                               # 全项目 lint（pyproject.toml 配置）
python scripts/setup-tools.py --check                # 外部二进制只读校验
python scripts/doctor.py --serial COM7               # C 组只读体检（串口探针 opt-in）
python scripts/doctor.py --serial /dev/cu.usbserial-0001   # macOS 串口名（Linux /dev/ttyUSB*）
python scripts/d-platform-probe.py                # D-1 三平台路径 / 提示守卫，42/42
python scripts/l1l4-probe.py                      # L1-L4 架构守卫 + mock 端到端目标，45/45
python -m host.task_runner --goal "打开抖音搜索漂白" # L4 目标驱动编排（mock 下 5/5 步）
python -m host.task_runner --interactive          # L4 单行指令流，无文件桥
```

`ANDROID_AGENT_TRANSPORT`：`ble`（默认，`...0010` 加密 CLI）/ `plain`（`...0000` 明文调试，无需 PAIR 窗口）/ `mock`（离线）。
`ANDROID_AGENT_HOME` 指定 `client_id.bin` / `pair_key.bin` / `history.jsonl` / `intents.json` / `MEMORY.md`
的位置，默认在 Windows `%APPDATA%\androidagent`、macOS / Linux
`$XDG_CONFIG_HOME/androidagent`（或 `~/.config/androidagent`），**不在仓库内**
（K 是长期密钥，绝不提交）。完整从零流程见 `docs/QUICKSTART.md`。

低延迟取帧还需要两个外部二进制（不是 pip 包）：

- `adb`：`ANDROID_AGENT_ADB` 显式覆盖 → 本平台 `tools/platform-tools/adb[.exe]` → PATH 里的 `adb`（`config.resolve_adb()`，D-1）。用 brew / 包管理器装的 adb 会被自动找到；Windows 行为与旧版一致。
- `scrcpy-server-v3.3.1`：`tools/scrcpy/scrcpy-server-v3.3.1`，需 `adb push` 到 `/data/local/tmp/scrcpy-server.jar`。
- `ffmpeg`：Windows 下 `tools/ffmpeg/ffmpeg.exe` 是静态单文件 **ffmpeg 9.0.2**（gyan.dev essentials build，取自 `imageio-ffmpeg` wheel），自带 H.264 解码 + MJPEG 编码，不依赖任何 DLL 或剪映安装目录；macOS / Linux 用系统包管理器装（文件名无 `.exe`），`setup-tools.py` 会按平台给提示。`find_ffmpeg()` 顺序为 `ANDROID_AGENT_FFMPEG` → `tools/ffmpeg/` → PATH → 已知安装目录，并用 `-version` 实跑校验（旧的 473 KB loader / 剪映目录依赖已移除）。

常用开关：`ANDROID_AGENT_SCRCPY=0` 关闭 scrcpy 回退到纯 screencap；`ANDROID_AGENT_SCRCPY_POWER_ON=1` 仅用于无头 bench（生产默认关，唤醒屏幕归 BLE HID `wake` 管）；`ANDROID_AGENT_BLE_ADDRESS` 在系统把 HOGP 当鼠标、广播名变 `None` 时直接 pin 板子地址（macOS CoreBluetooth 给的是 UUID 而非 MAC，填 bleak 扫描出的 UUID）；`ANDROID_AGENT_SCRCPY_LOG` 把 scrcpy server 日志写到临时文件（E6 smoke 用来断言 `Device clipboard set`）；`ANDROID_AGENT_CALIBRATION_{WARN_DELTA,DRIFT_DELTA,MAX_AGE_DAYS}` 调 E8 阈值。

## 模块

| 模块 | 职责 | 关键来源 |
|---|---|---|
| `cli_client.py` | 上游 `esp32agent` 加密 CLI 协议（X25519→HKDF→AES-128-GCM，12B tag，C/B/V 三流）；`find_board()` 带 service UUID 兜底与地址 pin | P0-7 20/20 黄金向量 + 真机 12/12 |
| `config.py` | 唯一常量源：`k=2.03973` / `b=-0.877` / `Span{530,1166}` / `SPEED=2` / 屏幕 1080×2376 / scrcpy 与边界常量 | `docs/calibration.md` |
| `session.py` | `ReplyRouter` 命令/回复匹配；`BleSession` / `PlainSession` / `MockSession`；重连只 HELLO 不重新 PAIR | `docs/protocol.md` |
| `frame_source.py` | **scrcpy 最新帧优先**，`adb exec-out screencap -p` 回退；`hoveringPointers` 实时光标、黑屏/AOD 检测 | `scripts/calibrate.py` |
| `scrcpy.py` | scrcpy-server v3.3.1（`raw_stream=true` 裸 Annex-B H.264）+ ffmpeg 解码 + 最新帧缓存 + `SET_CLIPBOARD` | scrcpy v3.3.1 源码 + 真机 22/22 |
| `pointer.py` | Home-to-Target 换算（`d=k·N+b` 反解）、`aim` 二次修正，纯函数可离线断言 | `docs/calibration.md` |
| `actions.py` | 14 个设备工具 → 固件命令 DSL；`paste_text` 中文/Unicode；`path`/`circle` 连续笔画；HOME/BACK/RECENTS 策略 | `docs/protocol.md`、`docs/p0-6-key-matrix.csv` |
| `validate.py` | P0-9 统一边界：有限数值、类型、clamp、控制字符、命令长度、key combo、intent step、密钥/验证码拒绝 | `docs/daemon-protocol.md` |
| `strokes.py` | G：像素折线/圆 → 预算安全的整数 HID `move` 序列（长边拆分、位移守恒、闭合圆）；纯函数无 I/O | `firmware/src/config.h`、`host/config.py` |
| `intents.py` | `intent_*` 写入端：原子写 `intents.json`、0-1000 屏幕单位 replay、导入导出 | — |
| `link_worker.py` | 全新 Python 子进程里跑真实 bleak/GATT 链路；K / client_id 只经 stdin，不落盘 | P0-7 WinRT abort 规避 |
| `resilience.py` | daemon 侧自动重连 facade：`REPLAY=False`，被中断的命令返回 `command NOT replayed -- retry` | — |
| `calibration_health.py` | E8：漂移分级（ok/warn/drift）、30 天复标、换机/换分辨率检测；只读 adb，基线写 `AGENT_HOME/calibration-meta.json`，不碰 `docs/calibration-*` | `docs/calibration.md` |
| `hogp_guard.py` | E9：从 GATT 服务/特征 UUID 判定 Windows HOGP 接管，失败时给出「忘记设备 / 独立 dongle」中文建议；纯函数可离线断言 | `docs/p0-findings.md` |
| `observations.py` | P0-2：截图→动作绑定的有界内存存储（60 s TTL、消费/作废/过期/分辨率变化），纯决策可注入 `now` | `docs/daemon-protocol.md` |
| `capabilities.py` | P0-3：能力协商的纯数据（允许按键/修饰键与固件 `kKeyNames[]` / `pressCombo()` 同源，由 `p0-status-probe.py` 静态比对） | `firmware/src/command.cpp` |
| `daemon.py` | MCP JSON-RPC 2.0 over stdio，**28 工具（14 设备 + 14 本地）**；`TOOLS` 是 schema、`HANDLERS` 是分发注册表（`ToolHandler`：`fn`/`kind`/`binds`/`content`），四个分类集合与 `observation_id` 注入均从注册表派生；`format_tool_content()` 负责 content 定型，`MCPServer.handle` 不认识业务工具名；stdout 只出 JSON-RPC | `docs/daemon-protocol.md`、`docs/agent-rules.md`、`../AGENTS.md` |
| `__main__.py` | `python -m host` 入口 | — |

### 28 个工具

- **设备（14）**：`screenshot`、`tap`、`longpress`、`swipe`、`type_text`、`paste_text`、`press_key`、`press_button`、`scroll`、`path`、`circle`、`device_info`、`calibrate`、`wake`。
- **本地（14）**：`history_show`、`intent_list`、`intent_show`、`intent_save`、`intent_delete`、`intent_run`、`intent_export`、`intent_import`、`device_status`、`stop`、`link_status`、`video_status`、`memory_recall`、`memory_add`。

E 组新增的返回字段（不改变工具数量）：

- `paste_text`：新增 `lines`；`V.clipboard_text()` 允许 LF/TAB/CR（剪贴板是二进制长度前缀消息），仍拒绝 NUL/ESC/DEL/C1 与超长。`type_text` 继续用严格的 `V.text_safety()`（拒绝所有控制字符，ASCII-only）。
- `device_info`：新增 `calibration`（E8 健康评估）；`calibrate`：新增 `health`（把实测 k 一并评估）。
- `video_status`：新增 `sourceResolution` / `resolutionMismatch` / `calibrationHint`，视频源分辨率与标定不符时不再静默缩放而不提示。
- 连接阶段：E9 在 GATT 缺 `...0010` / `0011/0012/0013` 时中止并给出可操作建议；连接超时/扫描失败的错误信息也附带提示。

G 组新增 / 扩展（2026-11-29，+2 设备工具 → 26）：

- `scroll` 新增 `pan` 参数：`amount`（纵向 Wheel，lines）与 `pan`（横向 AC Pan）各 −127…127，一次 HID 报告同时送出；返回 `pan` / `axes`。固件 `scroll V H` 从 P0 起就是双参数，改动只在 host 侧（`actions.py` 原本写死 H=0）。
- `path`（2–20 个像素点）与 `circle`（圆心 + 像素半径 + 8–48 段）：`host/strokes.py` 把折线离散成 `press` + N 条 `move dx dy step` + `release`，返回 `segments` / `reports` / `samplePoints`。**每条多边形边必须是一条独立 move**（固件把单条 move 走成直线，合并会让圆退化成弦）；长边按 `MOVE_MAX_REPORTS=1200` / `MOVE_MAX_UNITS=4096` 自动拆分，整数端点保证位移守恒。
- 安全：`press` / `release` 在 `try/finally` 配对，某条 `move` 失败也不会让手机一直按住左键；链路断开时固件 P0-8 会兜底释放。单条笔画上限 64 条 move / 6000 报告。
- `intent` step 新增 `path` / `circle`（0–1000 屏幕单位），`scroll` step 新增 `pan`；`replay_args()` 把半径按宽度换算到两个轴，保证圆不被拉成椭圆。`history` 只记录 `strokePoints` 数量而不是整条点列。

P0 组新增 / 扩展（2026-11-29，+2 本地工具 → 28，纯 host 侧、未重新烧录）：

- **observation 契约**：`screenshot` 多返回 `observationId` / `frameTime` / `observationTtlSeconds` / `observationStrict`；12 个输入工具接受可选 `observation_id`，在**任何 HID 报告发出之前**拒绝 unknown / expired（60 s）/ consumed / superseded / resolution-changed。成功的输入消费观察，失败不消费（可用同 id 重试）。默认宽松以兼容旧调用，严格模式由 `ANDROID_AGENT_OBSERVATION_STRICT=1` 打开；`intent_run` 内部回放跳过绑定。实现见 `observations.py`。
- **`device_status`**：本地只读工具，聚合协议/版本/transport、link / video / observation 状态、screen / calibration 快照与 `capabilities`（动作白名单、允许按键与修饰键、按钮、双轴 scroll、笔画预算、文本/剪贴板策略、intent 单位与步数上限、急停工具名）。**不发板子命令、不碰 adb**，离线探针用 spy 断言命令数为 0。
- **`stop`**：作废全部观察 + 发固件 `reset`（`ble_hid_release_all()` + `holdUntil=0`）释放按住的 HID 键/按钮并取消 `press_for` 定时按住；只发 RELEASE 状态、不注入任何输入事件，**链路保持**（P0-8 兜底真实断连）。`Actions.emergency_release()` 是唯一发出命令的入口。
- 校验：离线 `p0-observation-probe.py` **38/38**、`p0-status-probe.py` **40/40**；真机 `ble` 通道 `device_status` / `stop` PASS（`reset` 收到板子回复、`released=true`、链路保持）。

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
- **两套文本策略**：进固件命令行的文本（`type_text`）拒绝所有控制字符；进剪贴板的数据（`paste_text`）保留 LF/TAB/CR，因为 scrcpy `SET_CLIPBOARD` 自带 4 字节长度前缀、不经过 256 字节命令行解析器。
- **正式口径 ≠ quick 自检**：`k=2.03973` 是 STEP=2 正式标定（R²=0.999986）；`calibrate.py --quick` 的 k≈2.15 是不同 SPEED 的链路自检值，E8 只给 warn 不判失败，正式复标用 `scripts/calibrate-focus.py`。
- **WINRT ACL 冷却**：刚断开的 BLE 链路在 Windows 上需数秒释放；E6/E7/G smoke 启动 daemon 失败会自动冷却 8 s 重试，被 `NOT replayed -- retry` 打断的命令轮询 `link_status` 恢复后重试，而不是固定 sleep。
- **笔画必须逐边下达**：固件 `movePaced()` 把一条 move 匀速走成直线，因此 `circle` 的每条边都是独立命令；`STROKE_MAX_COMMANDS=64` 必须 ≥ `CIRCLE_MAX_SEGMENTS+1`，否则默认 36 段圆会被预算误杀。超屏坐标夹到物理边界，长边拆分而不 clamp（clamp 会静默压扁图形）。
- **观察绑定先于动作**：带 `observation_id` 的输入动作必须先通过 `ObservationStore.validate()`；默认宽松（不传 id 与旧版一致），严格模式由环境变量开启。`screenshot` 会作废旧观察，成功输入会消费它，所以「一图一动作」不是建议而是契约。
- **急停只释放、不注入**：`stop` 唯一发出的固件命令是 `reset`（释放所有 HID 状态 + 清 `holdUntil`）。不要给急停加 `home` / `click` / `key`，也不要让它断开 BLE 链路；链路断开时的释放由 P0-8 负责。
- **加工具只改两处**：`TOOLS`（对外 schema）+ `HANDLERS`（怎么产出 data）。`DEVICE_TOOLS` / `LOCAL_TOOLS` / `INPUT_TOOLS` / `ASYNC_LOCAL_TOOLS` 与 `observation_id` schema 注入都从 `HANDLERS` 派生，**不要再手抄一份列表**，也不要往 `Runtime.call` 里加 `if name == ...` 分支；`s-handlers-probe.py` 会在漏注册时立刻报错。- **平台路径不要写死**：`adb` / `ffmpeg` 的二进制名与默认目录按 OS 分派（`config.resolve_adb()` / `scrcpy.find_ffmpeg()`）；诊断文案按平台给（CoreBluetooth 授权与 Terminal.app、BlueZ 权限、Windows HOGP 缓存）。新增外部工具时同步 `setup-tools.py` 的三平台提示与 `d-platform-probe.py` 守卫。**macOS 真机双 central 未实测**，只标实验性，见 `docs/QUICKSTART.md`。完整约定见根 `AGENTS.md`。

## 验证状态

- `p1-probe.py` **62/62**、`p1b-probe.py` **73/73**、`p1c-probe.py` **56/56**、`p0-89-probe.py` **81/81** —— MCP 信封、28 工具、双轴 scroll / path / circle 契约、指针数学对齐 P0 标定、`build_request` 契约形状、真实 `python -m host` stdio 子进程往返、intent 原子写、自动重连策略、SET_CLIPBOARD 线格式、FrameSource 回退、固件断连/边界守卫，以及 espressif32 8.0.0 / NimBLE 2.6.0 迁移守卫。
- `p1-smoke.py --transport plain --with-actions` **真机 PASS** —— `device_info` 读到 `fw 0.1.0` / `diag sent=961`，`screenshot` 为 1080×2376 非 mock PNG，`calibrate` 实测 k=2.02067（Δ=0.019），`wake` / `press_button HOME` 正确映射到固件命令。
- `p1-reconnect-smoke.py` **10/10** —— 杀掉 worker 后 daemon 自动拉起全新子进程，worker PID 两次变化、`reconnects>=1`，daemon 本身不重启。
- `scrcpy-smoke.py` **22/22** —— 1080×2376 帧持续解码，`FrameSource.capture()` 命中 `scrcpy` 且 <150 ms，live 0.0 ms vs `screencap` 539.4 ms，`SET_CLIPBOARD` 写入中文后设备日志出现 `Device clipboard set`。
- smoke 时手机处于 `Dozing`，`screenshot` 正确返回 `screenOff=true`；随后 `wake` 使 `mLastWakeTime` 更新，屏幕点亮后按超时自动熄灭，闭环成立。
- **E 组（2026-11-28 真机）**：`e6-tools-smoke.py` **56/56**（中文短/长文本、多行、emoji、NUL/超长拒绝、`intent_*` 全流程、`video_status`、`history_show`、scrcpy 日志 `Device clipboard set`）；`e7-link-stress.py --rounds 3` **32/32**（3 轮 kill worker 自动恢复、新 PID、`reconnects=3`、bond 与 HID 保持、一次观测到 `peers=2`）；`e9-hogp-check.py --transport ble` 真机 20 个服务/特征完整、`takeover=false`；`python -m host.calibration_health` 探测 PHY110 / 1080×2376 并写入基线。离线 `e-probe.py` **84/84**、`e9-hogp-check.py --offline` **11/11**。
- **G 组（2026-11-29 真机）**：`g-probe.py` 离线 **130/130**（固件/宿主预算同源、HID 描述符 AC Pan、命令序列录制、失败注入后仍 release、几何守恒、越界拒绝、intent 归一化）；`g-stroke-smoke.py --transport ble` 真机 **29/29**（双轴 scroll 含 pan 边界/clamp/默认 0、path 2 段、circle 36/8 段、非法参数拒绝、intent dry-run、history、HID 与 bond 保持），前后截图的「指针位置」叠加层可见 `dX: -400.2` 与蓝色轨迹；`--transport mock` 离线 **25/25**。全程未改固件、未重新烧录。
- **P0 三步（2026-11-29）**：工程基座 `pyproject.toml` / LICENSE / NOTICE / CHANGELOG / tag `v0.2.0` / pytest 适配 / ruff / CI / C 组 `setup-tools.py` + `doctor.py`（当时 `pytest -q` 14/14、`ruff check .` 全绿、`doctor --offline` PASS；S 级后 17/17）；observation 契约 `p0-observation-probe.py` **38/38**；能力协商与急停 `p0-status-probe.py` **40/40**。**真机 ble 验证**：daemon `ready transport=ble tools=28`、`device_status` `connected=true` / `toolCount=28`、`stop` 发 `reset` 后 `released=true` / `error=null` / `linkConnected=true`。手机 adb 当时不在线（无线拒绝、USB 未接），故 e6 / g-stroke 等依赖手机的 smoke 本轮未重跑；`e9 --transport ble` 的 GATT 发现撞 WinRT 瞬时抖动超时（已按 E9 给出中文建议），与纯 host 侧改动无关。串口 `doctor --serial COM7` 只读探针返回 `1 info => ok {"fw":"0.1.0","board":"esp32-wroom32e"}`。
- **架构 S 级（2026-11-29，纯 host 侧）**：`s-handlers-probe.py` **38/38**（注册表完整性、派生集合、schema 注入、协议层解耦的源码静态断言、`format_tool_content` 纯函数、mock 下 28 个工具全量分发）；`pytest -q` 当时 **17/17**（正常与 cp1252 两种 locale；D 级后 18/18）、`ruff check .` 全绿。28 工具契约、observation / history / intent 回放语义逐项保持；根 `AGENTS.md` 把踩坑铁律搬进仓库。未改固件、未重新烧录。
- **D 级（2026-11-29，跨平台收口）**：`d-platform-probe.py` **42/42**（adb 解析四支、三平台 ffmpeg / adb / 串口 / BLE 提示、E9 分类器不变、pyproject / CI / QUICKSTART 静态断言、取证文件脱敏）；`pytest -q` **18/18**（正常与 cp1252 两种 locale）、`ruff check .` 全绿。CI 新增 `macos-latest` × Py 3.12 只跑离线套件；Windows 的 `C.ADB` 仍指向原有 `adb.exe`，`setup-tools --check` / `doctor --offline` 三项外部二进制全 ok。未改固件、未重新烧录。
- **L1-L4 编排架构（2026-11-29 首次真机任务后，纯 host 侧）**：`link_guard.py`（串行化 CLI 写 + idle 探活 + 半开重试，修掉 3 s ping 误判断链）、`screen_source.py`（scrcpy 连续帧稳态判定）、`ui_hierarchy.py`（只读 bounds / focus）、`device_session.py`（观察→动作→断言→重试闭环）、`task_runner.py`（目标驱动入口，非 MCP 工具）。`scripts/l1l4-probe.py` **45/45**（含 mock 端到端 5/5 步），`pytest -q` **20/20**（正常 + cp1252）；stdio 读写两端显式 UTF-8。**28 工具契约不变、未改固件、未重新烧录**；真机复测待做。
- 全量 P0 回归见 `docs/regression-2026-11-28.md`。

## 后续

- 固件已 `erase + upload` 真机验证（P0-8 / P0-9 / NimBLE 2.x 迁移），Android HID、双 central 与 worker 反复重连均通过；详见 `docs/regression-2026-11-28.md`。
- `unpair` 语义已拆分：固件新增 `unpair-cli`（只清 CLI 配对、保留 Android HOGP bond），`scripts/p0-7-cli.py` 改用它；原 `unpair` 仍为全清。
- E7 的 `--screen-cycle`（手动熄屏 → BLE HID `wake`）与 `--dual-drop`（CLI worker 与 HOGP 同时断开后双 central 恢复）需人工配合手机操作，脚本与只读判据已备好；adb 全程不注入输入。
