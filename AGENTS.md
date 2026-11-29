# AGENTS.md

本仓库的开发约定，以及**从代码里看不出来**的踩坑。
在当前仓库里动手之前先读一遍；改了约定或踩了新坑，请同步更新本文件。
`.workbuddy/memory/` 是会话辅助，**本文件才是随仓库分发的权威副本**。

## 1. 定位与红线

- ESP32-WROOM-32E 是「手」（BLE HOGP 鼠标/键盘），电脑侧 Python 运行时是
  「脑」，adb/scrcpy 只是「眼」。
- **adb 绝不注入输入动作**。允许：按需取帧（`screencap -p`，§9 已移除
  scrcpy 视频流）、写剪贴板**数据**（scrcpy CONTROL 通道 `SET_CLIPBOARD`）、
  只读诊断（`dumpsys` / `getprop` / `getevent` / `uiautomator dump` 取
  bounds）。所有 tap / swipe / key / 笔画只走 BLE HID 报告。
- 三条链路：Android ↔ 板子 HOGP、电脑 ↔ 板子 `...0010` 加密 CLI（第二个
  central）、电脑 ↔ 手机 adb（不需蓝牙）。双 central 并存靠 `ble_poll()`
  每秒幂等重启广播。
- 派生自 `onehumanbeing/esp32-iphone-agent`（MIT）。**必须保留 Henry Yuan
  署名**（`LICENSE` / `NOTICE` / README / `firmware/*upstream*`）。

## 2. 语言与依赖（已定，不要「升级」）

- 电脑侧：**纯 Python >= 3.10**，单一项目根。不装 Go、不引 Node/TS 构建链、
  不上 Web 框架。固件：**PlatformIO + Arduino + NimBLE-Arduino**。
- 不要因为「性能」换语言：瓶颈是 BLE HID 报告往返、WinRT 蓝牙栈、adb /
  scrcpy 外部进程，全是 I/O；换 Go/Rust 不会更快，却要重写 bleak 的
  WinRT HACK、20/20 加密黄金向量、SET_CLIPBOARD 字节协议和全部 probe。
  （ffmpeg 视频解码器已移除，见 §9。）
- `pyproject.toml` 是依赖 / 工具配置的唯一权威，`requirements.txt` 只是文本
  镜像，改依赖两处都要动。CI 覆盖 Ubuntu/Windows × Py 3.10/3.12 与
  macOS × Py 3.12（仅离线套件；macOS 真机 BLE 双 central 未实测）。
- 固件依赖锁在 `firmware/platformio.ini`：`espressif32@^8.0.0`（IDF 5.5 /
  GCC 14.2）+ `h2zero/NimBLE-Arduino@^2.6.0`。升级前读 `docs/PORTING.md` §10。
- **平台支持级别**：Windows 是唯一完整真机验证平台；macOS / Linux 只保证离线
  回归通过，需自行装 `adb` + `scrcpy-server`（**不再需要 ffmpeg**，§9），
  真机 BLE 双 central 标实验性。完整说明见 `docs/QUICKSTART.md`。
  **不要为了 Mac 换语言或重写 BLE 层**。

## 3. 用户偏好与开发流程

- 中文沟通；**增量调整**；**先跑全量回归再开发新阶段**；**先看效果再优化**。
- 每个阶段：① `git status` 确认干净 ② 跑基线回归 ③ 小步改动 ④ 每步
  `ruff check .` + `pytest -q` + 相关 probe ⑤ 文档 / 记忆同步 ⑥ 小步 commit。
- 只改电脑侧 Python 时**不要重新烧录**；固件改动才需要 `pio run -t upload`。
- 改仓库已有文件用编辑工具，**不要用 Python `Path.write_text()`**：Windows
  下会把 LF 写成 CRLF，造成整文件 diff 污染。
- `importlib.util` 动态加载含 `@dataclass` 的模块，必须先
  `sys.modules[spec.name] = mod`，否则注解解析报 `NoneType.__dict__`。

## 4. 验证清单（每次提交前）

```bash
python -m ruff check .
python -m pytest -q                              # 22/22
PYTHONIOENCODING=cp1252 python -m pytest -q      # 22/22，模拟 Windows CI
python scripts/p1-probe.py                       # 62/62
python scripts/p1b-probe.py                      # 73/73
python scripts/p1c-probe.py                      # 58/58（control-only clipboard 契约）
python scripts/p0-89-probe.py                    # 83/83（含 RECOVERY_FOREVER / cooldown 守卫）
python scripts/e-probe.py                        # 86/86（E8 改为无视频流语义）
python scripts/g-probe.py                        # 130/130
python scripts/p0-observation-probe.py           # 38/38
python scripts/p0-status-probe.py                # 40/40
python scripts/s-handlers-probe.py               # 38/38
python scripts/d-platform-probe.py               # 44/44（三平台路径 / 提示 / ffmpeg 非必需）
python scripts/l1l4-probe.py                     # 56/56（L2 on-demand 稳态采样 + 慢 adb 最小样本守卫）
python scripts/mcp-client-smoke.py               # 30/30（真·MCP client stdio 握手 + instructions + 稳态证据）
python scripts/mcp-degraded-probe.py             # 25/25（离线存活 + 永久恢复 + diagnosis + instructions 守卫）
python scripts/e9-hogp-check.py --offline        # 11/11
python scripts/g-stroke-smoke.py --transport mock # 25/25
python -m host.cli_client --vectors docs/upstream-cli-vectors.json  # 20/20
python scripts/setup-tools.py --offline --json   # ffmpeg = skipped（不再必需）
python scripts/doctor.py --offline --json        # failures: []
```

CI 在 `main` push 后自动跑 5 个 job（ubuntu / windows × py3.10 / 3.12 +
macos × py3.12）。macOS job **只跑离线套件**：没有蓝牙权限、没有下载外部二进制，
因此真机 BLE 双 central 必须由人在 Mac + 板子上验证，不能靠 CI 宣称支持。
Windows runner 的 cp1252 是**故意保留**的 hostile-locale 回归环境，不要在 CI
里设 `PYTHONIOENCODING` 去「修好」它。

## 5. 串口 / 烧录 / bond

- CP210x：`serial.Serial(...)` 打开**前**必须 `dtr=False; rts=False`，否则
  板子复位、BLE 断链。`platformio.ini` 已设 `monitor_dtr=0` / `monitor_rts=0`。
- 串口名按平台：Windows `COM7`、macOS `/dev/cu.usbserial-*`、Linux
  `/dev/ttyUSB*`；`doctor.py --serial` 与 `ESP_PORT` / `--port` 都接受这些名字。
- `unpair` = 全清：`cli_session_forget_all()` + `deleteAllBonds()`，**会清掉
  Android HOGP bond**，手机不再认板、须手动重配。`unpair-cli` = 只清 CLI
  配对、保留 bond。`scripts/p0-7-cli.py` 用 `unpair-cli`，RTS 硬复位后
  Android 自动重连。
- 判据：`adb shell dumpsys input | grep "ESP32 Agent"` 应同时见 Mouse 与
  Keyboard。注意 `wake` 脚本里 `board.cmd("reset")` 是固件状态归零，`keys`
  里 `reset_settings()` 是重置 Android 设置，**都不是硬件复位**。
- `pio run -t erase` 会清 bond（Android 需手动重配）；**只 upload 不 erase
  保留 bond**、自动重连。跨 IDF 4.4 → 5.5 bond 重建正常。
- `LongPathsEnabled=1` 必须保留（esp-matter 有 72 条 >260 字符头文件路径）；
  IDE 后台进程会独占 `.pio/packages.lock`，CLI 卡住先关 IDE。

## 6. BLE / WinRT

- Windows 把板子认成蓝牙鼠标后只返回缓存的标准 HID 服务：先在系统里
  「忘记」设备让板子重广播。`host/hogp_guard.py` 自动检测并在失败时给中文
  建议；`cli_client.ble_connect_kwargs()` 用 `BluetoothCacheMode.UNCACHED`。
- 同进程重连会 abort：**真实重连必须放全新子进程**（`link_worker.py` /
  P0-7 `--phase2`），密钥与 `client_id` 只经 stdin 传、不落盘。
- 硬杀 worker 后 ACL 释放有竞态：`resilience.py::LINK_RELEASE_S=5.0`。
  连续启停冷启动可 >45 s，smoke 必须等 stderr `ready transport=`、按
  JSON-RPC `id` 匹配回复、重启前 8 s 冷却。
- E9 GATT 发现偶发 WinRT 抖动超时，属环境而非代码；脚本已给中文建议。
  冷启动 `home` 偶发 8 s 超时会回 `command NOT replayed -- retry`，smoke 用
  `tool_retry()` 轮询 `link_status` 恢复后重试。

## 7. 加密 CLI / plain 通道

- `Link.recv()` 必须返回**完整 DATA 帧**；首字节是 GCM AAD，剥掉会
  `InvalidTag`。上游黄金向量 20/20 在 `docs/upstream-cli-vectors.json`。
  PAIR 窗口 180 s；密钥落 `AGENT_HOME`（Windows `%APPDATA%\androidagent`、
  macOS / Linux `$XDG_CONFIG_HOME/androidagent` 或 `~/.config/androidagent`，
  与 `config.agent_home()` 一致），`client_id.bin` / `pair_key.bin` **绝不入库**。
- plain 通道曾归因「NimBLE 2.x / WinRT 缓存」是**错的**：真因是
  `PlainSession._send()` 给 GATT 写入加尾部 `\n`，被 P0-9 `command_push()`
  当控制字符静默拒绝。已去掉换行、固件容忍至多一个尾部 CR/LF 并打日志；
  **中间控制字符仍然拒绝**。

## 8. 固件命令 / HID / 笔画

- HID 三类 Input Report：相对鼠标 5 B `[buttons][dx][dy][wheel][pan]`、
  键盘 8 B、Consumer Control 2 B；横向 AC Pan 在描述符里是 `0x0A 0x38 0x02`。
- `wake`：全零鼠标报告被 Linux `hid-input` 丢弃，固件发 `+1/-1` 净零双报告
  （`WAKE_GAP_MS=20`），熄屏约 212 ms 唤醒（真机 355 ms）。
- **笔画必须逐边**：固件 `movePaced()` 把一条 `move` 走成直线，折线 / 圆每条
  边都要独立一条 `move`（合并会把圆退化成弦）。默认 36 段圆 = 36 条命令，
  所以 `STROKE_MAX_COMMANDS=64` 必须 ≥ `CIRCLE_MAX_SEGMENTS+1`，
  `STROKE_MAX_REPORTS=6000`。长边按 `MOVE_MAX_REPORTS=1200` /
  `MOVE_MAX_UNITS=4096` **拆分而不 clamp**（clamp 会静默压扁图形），整数 HID
  端点保证位移守恒。`press` / `release` 在 `try/finally` 配对；真实断连由
  P0-8 兜底释放。
- `path` / `circle` **固件命令表里没有**（上游只在 iOS Actor prompt 层），纯
  host 侧翻译成 `press + N×move + release`，不要为此烧录。`scroll V H` 的 H
  （AC Pan）固件一直有，只是 host 曾写死 `0`。
- P0-8：`onDisconnect` 按 `getConnHandle()` 区分、`hidPeers[]` 逐连接订阅
  记账；电脑侧 CLI 断连**不杀** Android HID。P0-9：严格 strtol、报告预算、
  控制字符拒绝、`CLI_PLAIN_CAP` 截断；`host/validate.py` 与固件同源。

## 9. 按需取帧 / scrcpy 控制通道（2026-11-29 重构，ffmpeg 已移除）

- **常驻 30 fps H.264 / ffmpeg 视频流已整体删除**。旧实现的代价：首个
  `screenshot` 冷启动必回退 `screencap`、HOGP takeover 后 0 帧、
  ~100 MiB ffmpeg 依赖 + 两个 socket / 三个线程常驻、把「流」当「快照」
  拿到动画中间帧（正是首次真机的截图时机 bug）。
- **取帧 = 按需 `adb exec-out screencap -p`**：`host/screen_source.py`
  主动抓一小串帧（上限 `FRAME_CAPTURE_MAX_SAMPLES=12`），转 64px 灰度指纹，
  连续 `STABLE_FRAME_COUNT=3` 帧差 < `STABLE_FRAME_DIFF=1.8` 才算稳态；
  超时/采样上限则照样返回最新帧但带 `stable=false` + `STALE` 警告。
  **`STABLE_FRAME_TIMEOUT_S=4.0` 是软超时，只在已采够 `count` 帧后才生效**：
  慢速无线 adb 单帧可达 ~3.7–7.5 s，旧逻辑在 2 帧（< 3）就超时返回，
  那是「不可判定」却被标成 STALE，外部 Agent 永远不敢动作；真机
  `--live-loop` 实测修复前 `frameSamples=2 / settledSeconds=7.464 /
  stable=false`，修复后 `frameSamples=3 / stable=true / meanDelta=0.182`。
  `FRAME_CAPTURE_MAX_SAMPLES` 必须 ≥ `STABLE_FRAME_COUNT`（硬上限兜底）。
  抓帧走 `asyncio.to_thread`，绝不阻塞 MCP stdio 事件循环（否则截图期间
  连 `link_status` / 后台恢复都答不了）。`capture_stable().as_dict()` 暴露
  `stable/stabilityReason/meanFrameDelta/frameSamples/settledSeconds/
  captureMode/screenOff`；`initialize.instructions` 明写「stable=false 不动作」。
- **scrcpy v3.3.1 只剩 CONTROL-ONLY 通道**：`video=false audio=false
  control=true tunnel_forward=true cleanup=false clipboard_autosync=false`。
  第一个 accept 的 socket 就是控制 socket（排空 1 个 dummy byte 后写
  `SET_CLIPBOARD`），没有 video socket / H.264 / 解码器。`latest_frame()`
  恒返回 `None`，`FrameSource.capture()` 自然走 screencap。真机实测
  （OPPO PHY110 Android 16）`SET_CLIPBOARD` 仍可用。
- `SET_CLIPBOARD`：type 9 + `sequence>0`（8 B BE）+ `paste=0` + len（4 B BE）
  + UTF-8。`cleanup=true` 会删设备 jar（p0-9 已踩）。中文 / 多行走
  `paste_text`（剪贴板**数据** + BLE HID `Ctrl+V`）；`type_text` 仍严格
  ASCII-only。`power_on` 生产默认关（唤醒归 BLE HID `wake`）。
- **host 侧所有 `subprocess.run` 必须 `stdin=DEVNULL`**：`adb shell` 启
  server 继承 stdin 会因 EOF 杀掉 session；更隐蔽的是启动期它会把 MCP
  client 发来的第一行 JSON-RPC 从 daemon 的 stdio 管道里读走
  （`initialize timed out`，见 §12b）。`adb forward` 后需 ~1.2 s 等
  设备端监听，否则 control socket 连不上。
- **ffmpeg 不再是运行时依赖**：`host.scrcpy.find_ffmpeg()` 是恒返回 `None`
  的兼容 shim；`setup-tools.py --check` 把它报为 `skipped / not required`。
  `scripts/scrcpy-smoke.py` / `scrcpy-probe.py` 保留为 LEGACY 协议记录，
  其 raw H.264 断言对当前运行时不成立，别再拿它们验收。
- `video_status` 是 28 工具契约里的**历史名字**，现在只报
  `mode/captureMode`（=`on-demand-stable-screencap`）、`video=false`、
  `ffmpeg=None`、`clipboardWrites`、控制 socket `ready`，不再有
  `rawStream / decodedFrames / lastFrameAgeS` 语义。

## 10. MCP / stdio 编码（CI 用两轮红换来的）

- daemon `_emit` / `_log` 必须走 `_write_utf8()` 写 `sys.stdout.buffer` 的
  UTF-8 **字节**，不能靠 Windows locale；`json.dumps(..., ensure_ascii=False)`
  里有中文（`device_info` 的 E8 标定提示）时 cp1252 会 `UnicodeEncodeError`。
- **读端同样要显式 UTF-8**：`daemon._read_utf8_line()` /
  `task_runner.read_utf8_line()` / `link_worker._read_utf8_line()` 从
  `sys.stdin.buffer` 读字节再 `.decode("utf-8")`。cp1252 下中文 UI selector
  会变成乱码并静默解析成 `target=None`（L4 交互模式踩到，已修）。
- 所有启动 `python -m host` 的客户端 `subprocess(text=True)` 必须带
  `encoding="utf-8"`。否则 cp1252 在 **reader thread** 里抛
  `UnicodeDecodeError`，异常不上传主调用、`stdout` 变 `None` →
  `AttributeError: 'NoneType' object has no attribute 'splitlines'`。
  本地 UTF-8 locale 下 `PYTHONIOENCODING=cp1252` **只改 stdio、不改
  subprocess 默认解码**，本地全绿不能证明 CI Windows 通过。
- `tests/test_probes.py` 有两条守卫（一条固定 cp1252 跑 `p1-probe`，一条静态
  断言所有 daemon 客户端都带 `encoding="utf-8"`）。新增客户端必须同时过守卫。

## 11. 契约 / 标定 / P0 三步

- 正式标定 `pixelsPerHidUnit=2.038`（R²=0.999986）、`STEP=2`、
  `Span{530,1166}`。`calibrate.py --quick` 的 k≈2.15~2.31 **只是链路自检值**，
  必须写临时目录，别覆盖 `docs/calibration-*.csv/json`。E8
  `calibration_health.py` 做 Δk 0.05/0.15 三级 + 30 天复标 + 机型 / `wm size`
  变化提示，基线存 `AGENT_HOME/calibration-meta.json`。
- `screenshot` 返回 `observationId`；输入动作带 `observation_id`
  （60 s TTL / 成功即消费 / 新截图取代 / 分辨率变化即拒 / 失败不消费可重试）。
  严格模式 `ANDROID_AGENT_OBSERVATION_STRICT=1` opt-in；`intent_run` 回放用
  `internal=True` 跳过绑定。
- `device_status` 是本地只读工具，**不发板子命令**；`stop` 作废全部观察 +
  固件 `reset`（`ble_hid_release_all()` + `holdUntil=0`）只发 RELEASE、
  **不注入输入**、链路保持（P0-8 兜底真实断连）。
- `host/capabilities.py` 的 `KEY_NAMES` / `MODIFIERS` 与固件 `kKeyNames[]` /
  `pressCombo()` 同源，由 `scripts/p0-status-probe.py` 静态比对；改任一处都要
  同步。
- `intent_save` 返回 `{"saved":true,"intent":{...}}`，要取 `intent` 层级；
  等待链路恢复不要固定 sleep，轮询本地 `link_status`。

## 12. host 架构（S 级收敛后）

- **`TOOLS`** = 对外 MCP schema（28 工具）；**`HANDLERS`** = 每个工具怎么产出
  data。**加工具只需改这两处**。`DEVICE_TOOLS` / `LOCAL_TOOLS` /
  `INPUT_TOOLS` / `ASYNC_LOCAL_TOOLS` 以及 `observation_id` schema 注入全部
  **从 HANDLERS 派生**，不要再手抄一份列表。
- `ToolHandler` 四个字段：`fn`（`(rt, args) -> dict` 或 awaitable）、
  `kind`（`device` 才写 history）、`binds`（发 HID 前要校验观察）、
  `content`（`image` 走 text + image 两段）。
- `Runtime.call` 只做通用编排：查表 → 校验观察 → 调 handler → 成功消费 →
  设备工具记 history。**不要往里加 `if name == ...` 分支**。
- `format_tool_content()` 负责 MCP content 定型，`MCPServer.handle` 是纯协议层，
  **不认识任何业务工具名**。
- `scripts/s-handlers-probe.py`（38/38）静态断言注册表完整性、协议层解耦，
  并在 mock 下把 28 个工具全部分发一遍。加工具忘了改 HANDLERS 会立刻红。

## 12b. L1-L4 编排架构（2026-11-29 首次真机任务后，纯 host 侧）

首次真机「打开抖音搜索漂白」失败暴露的**不是底层链路**（BLE / 28 工具 /
标定 2.86 px / TTL / 自动重连全绿），而是 **host 侧缺编排闭环**。四层一起补，
**不改固件、不重新烧录、28 工具契约一字不变、adb 仍只读**：

- **L1 `host/link_guard.py`** —— `LinkGuard` 用一把 `asyncio.Lock` 串行化所有
  CLI 写（业务命令 + `ping` 都走 `guard.command()`）。旧 `_watchdog` 每 5 s
  无条件发 `ping`（`timeout=3.0`，比 `COMMAND_TIMEOUT_S=8.0` 短）且与业务命令
  并发写同一 GATT 特征，`CryptSession.send()` 的 GCM 计数器会交错；一次超时
  就 `broken` → 杀 worker → 5 s 冷却 → 45 s+ 冷启动，而 `REPLAY=False`
  （P0-8）让在飞命令全部 `NOT replayed -- retry`。**这才是「链路抖动」的真因**，
  不是玄学 WinRT 环境。现在只在**真 idle**（无 in-flight 且距上次命令
  ≥ `LINK_GUARD_IDLE_S`）时探活，单次失败先半开重试，连续
  `LINK_GUARD_FAILS` 轮才判 broken。真实断连仍走 `resilience` 全新子进程。
- **L2 `host/screen_source.py` + `host/ui_hierarchy.py`** —— scrcpy 是 30 fps
  **流**，旧代码只留 `_latest` 一帧 + `wait_settled()` 固定 sleep 0.18 s，
  所以总抓到动画中间帧。`ScrcpySession` 现在留一环形指纹缓冲（64px 灰度，
  32 KiB），`ScreenSource.capture_stable()` 等连续 N 帧帧差 < 阈值才返回，
  超时/`screencap` 兜底会如实标 `stable=false`，**绝不假装稳定**。
  `UiHierarchy` 用只读 `uiautomator dump /dev/tty` + `dumpsys window` 提供
  **精确 bounds** 与 `mCurrentFocus`；坐标一律由 selector 换算，**禁止目测**。
- **L3 `host/device_session.py`** —— `DeviceSession.step()` 把「动作前自动
  刷新观察 → bounds 取点 → 发动作 → 稳态 → 证据断言 → `tool_retry()`」收成
  单进程闭环。观察 id 每次动作前毫秒级刷新，消除 60 s TTL 与人的思考节奏
  博弈；**工具返回 ok ≠ UI 响应**，断言（focus / node / stable）才是判据。
- **L4 `host/task_runner.py`** —— 目标驱动的独立进程入口，**不是新 MCP 工具**
  （4 个 probe 硬断言 `len(TOOLS)==28`）。`python -m host.task_runner
  --goal "打开抖音搜索漂白"` 一次冷启动跑完；`--plan FILE` 用声明式
  plan（见 `docs/task-plan-douyin.json`）；`--interactive` 是 JSON-lines
  单行指令流，**下一步直接下发、不手搓 RPC、不落文件、不轮询**。
  milestone 的 `done_when` 让目标达成即跳过兜底步（文件夹 / 翻页）。
- **stdio 两端必须显式 UTF-8**：`_write_utf8()` 写字节，读端同理改为
  `_read_utf8_line()` 从 `sys.stdin.buffer` 读再 `.decode("utf-8")`；
  `daemon.py` / `task_runner.py` / `link_worker.py` 三处都改了。cp1252 下
  中文 selector 曾静默变成乱码 → `target=None`。CI 的 hostile locale 是故意保留的。
- 守卫 `scripts/l1l4-probe.py` **45/45**，含 mock 端到端（5 步 / 5 通过 /
  `done_when` 跳过 2 步）+ L1 半开重试 + L3 链路重试 + UTF-8 静态断言；
  pytest 适配 18 → **20**（正常 + cp1252）。

**真机注意**：`uiautomator dump` 在 ColorOS 无抽屉桌面/文件夹里可能拿不到
图标节点，plan 的 selector 要按实际 UI 树调整；这是数据适配，不是架构缺陷。
首次真机的 `open-douyin` 仍未在真机复测（任务被终止），下次务必先
`uiautomator dump` 拿 bounds，别再看图猜坐标。

### 接入边界（2026-11-29 MCP 接入验收）

- **`python -m host`（`androidagent` console script）是唯一对外入口**：MCP
  JSON-RPC 2.0 over stdio，28 工具。脑在**外部 MCP Agent**，按
  `docs/agent-rules.md` 的 `screenshot → 决策 → 动作 → screenshot` 循环走；
  GLM / UI 树 / 规则只是 client 侧的实现选择，host 不内置模型。
- `python -m host.task_runner` 是 **in-process 旁路**，自己 new 一个
  `Runtime`、绕开 `MCPServer` 与 stdio，不是 MCP 入口。§14 的「默认不做」
  指它会改变「脑在外部」的定位；现已实现，是否回正待拍板。
- `scripts/mcp-client-smoke.py` 从 `mcpServers` 配置拉起 server 子进程做
  真·握手（`initialize` → `notifications/initialized` → `tools/list` →
  `tools/call`），UTF-8 字节管道、按 JSON-RPC id 匹配，且**子进程一拉起
  就发 `initialize`**（真实 client 时序）。离线 29/29（含
  `initialize.instructions` 与 `screenshot` 稳态证据）、链路健康时真机
  `--live-loop`。其余 probe 都是 in-process 或手搓 `tools/call`，
  **不能代替接入验收**。
- **两个 MCP 入口缺口已修复（2026-11-29 重构）**：① `_h_screenshot` 改走
  `ScreenSource.capture_stable()`，返回 `stable/stabilityReason/
  meanFrameDelta/frameSamples/settledSeconds/captureMode`，`stable=false`
  附 `STALE` 警告；② 删除常驻 scrcpy/ffmpeg 视频流后，**首个 `screenshot`
  就是主路径**（按需 `screencap`），不再有解码器冷启动回退竞态。
- **`initialize.instructions` 把 Agent loop 写进协议本身**（参考上游
  `esp32agent mcp.go`）：`device_status → screenshot → 一个动作（带
  observation_id）→ 再 screenshot 确认`，`stable=false` 不动作，中文走
  `paste_text`，错误按 `diagnosis.action` 处理。外部 Agent 即使不读
  `docs/agent-rules.md` 也拿到契约。`host/diagnostics.py` 是纯函数分类器，
  把 `link down` / HOGP / WinRT 冷启动 / ACL 冷却 / adb offline 映射成
  `{code, phase, retryable, action, hint}`；`tools/call` 错误追加
  `{"diagnosis": ...}` content part，`link_status` 也带同一分类。
- 真机**连续冷启动**会撞 Windows HOGP takeover（`link worker ready failed:
  TimeoutError`，需系统蓝牙「忘记 ESP32 Agent 948C」再等重广播）。属
  系统级 BTHPORT 缓存，**不是接入或 host 代码缺陷**；验收脚本失败时会把
  server stderr 完整打到 `[NOTE]`，别误判成协议问题。
- **MCP server 的存活不得依赖真机在线**（2026-11-29 点 Trust 报
  `MCP error -32000: Connection closed` 的根因）：`Runtime.start()` →
  `R.connect()` → `ResilientSession.start()` 原本在初始连不上板子时抛
  `CommandError`，而 `daemon._amain()` 和 stdio server 是**同一个进程**，
  于是 `initialize` 都来不及回，client 只看到连接关闭。已改为降级存活：
  `connected=false` + 真实原因、`command()` 明确报 `link down`、
  `auto_reconnect=True` 时后台重连自愈。守卫 `scripts/mcp-degraded-probe.py`。
  板子离线时 server 仍需等一次 worker ready 超时（实测 13.4 s）才 ready。
- **`mcp.json` 的 `command` 必须写 Python 绝对路径**：本机系统 Python 3.12
  没装 `bleak`，只有 WorkBuddy 内置解释器
  （`~/.workbuddy/binaries/python/versions/3.13.12/python.exe`）有完整依赖；
  `"python"` 解析到哪个取决于客户端进程 PATH。另外 client 在连接失败后
  会  给条目写 `"disabled": true`，修好后要手动去掉再重新 Trust。
- **`initialize timed out` 的根因是握手路径，不是协议（2026-11-29）**：
  修掉 `Connection closed` 后 client 又报
  `MCP initialize timed out for "custom-mcp:androidagent"`。实测 `mock`
  通道 `initialize` 0.38 s，`ble` 通道**永不回**（20 s 后补发第二条立刻
  秒回）。两层原因：① `daemon._amain()` 把 `await rt.start()`（BLE 冷启动
  13–45 s / HOGP takeover）放在 stdio 读循环**之前**，压过 client 握手超时；
  ② 这十几秒里 `calibration_health.py` / `frame_source.py` / `scrcpy.py`
  的 `subprocess.run(...)` **继承了 daemon 的 stdin**，`adb shell` 把
  client 发来的第一行 `initialize` JSON 消费掉，server 开始读时管道已空。
  **所有 host 侧 `subprocess.run` 必须 `stdin=DEVNULL`**（§9 记的是同一坑
  的另一种表现：EOF 杀 session）。已对齐两个参考项目
  （`shenlan-ai/esp32-android-agent` 的 stdio bridge 复用常驻 workbench；
  上游 `esp32agent mcp` 按需连板）：`_amain()` 立刻进读循环，
  `Runtime.boot()` 后台初始化；`device_status.startup` / `link_status`
  如实报 `initializing → ready`，未就绪时 device 工具返回明确
  `CommandError` 而非 assert 崩溃。`mcp-client-smoke.py` 新增「启动即发
  `initialize` ≤5 s」「后台 boot 报 ready」两条守卫，
  `mcp-degraded-probe.py` 新增「握手路径不含 `await rt.start()`」「所有
  `subprocess.run` 带 DEVNULL」两条静态守卫。修后实测 `initialize`
  **0.42–0.51 s**、`tools/list` 0.008 s。
- 验收脚本**禁止先等 stderr 的 `ready` 日志再发 `initialize`**：那正是
  当初掩盖两个 bug 的写法。真实 MCP client 是进程一拉起就握手；
  `ready transport=` 只表示 stdio 就绪，硬件就绪看
  `device_status.startup.ready`。
- **「使用中等待冷却」与「MCP 连上但板子永久离线」已根治（2026-11-29
  重构，`host/resilience.py`）**，这是两个系统栈语义 bug，不是接入问题：
  - 旧 `command()` 在链路 down 时 `await wait_for(shield(reconnect_task))`
    或前台 `_open()`，把 `LINK_RELEASE_S=5.0` 的 WinRT ACL 冷却和 13–45 s
    冷启动**压进工具调用**，用户操作手机时看着它干等。旧 `_reconnect_loop`
    跑满 `MAX_ATTEMPTS=5` 就写 `reconnect exhausted` **永久放弃**，板子
    两分钟后回来也不会自动连回，除非人重启 server（MCP 仍连着，板子却
    一直 offline）。
  - 现在：`RECOVERY_FOREVER=True` 的后台任务带 capped backoff
    （`_recovery_delay`，上限 `RECOVERY_MAX_DELAY_S=30`）持续重试到连上或
    `close()`；`TOOL_CALL_RECOVERY_WAIT_S=0.0`，**工具调用永不为硬件等待**。
    `WorkerBackend.instant_reconnect=False`（真实 BLE worker 从不在工具调用
    里重开），`InProcessBackend.instant_reconnect=True`（mock 无 ACL、瞬时
    重开，保住离线契约确定性）。链路 down 时 `command()` 立即返回
    `DG.decorate()` 的可操作错误，后台照常恢复。
  - `LinkState` 新增 `phase`（initializing/connecting/ready/recovering/down）、
    `recoveryAttempts` / `recoveryActive` / `nextRetryS` / `diagnosis`，
    `link_status` 如实暴露；`policy.cooldown_paid_on_tool_calls=False`
    可被守卫断言。守卫见 `mcp-degraded-probe.py` / `p0-89-probe.py`。
  - **残留**：WinRT ACL 冷却与 HOGP takeover 是 OS 级客观事实，代码消不掉，
    但前者只在后台任务里支付、后者会被 `diagnosis` 明确诊断并给「系统蓝牙
    忘记设备」的 `action`，板子恢复后自动连回。**MCP 连接本身不再因此
    关闭、超时或永久降级**。
  - **⚠️ 双 central 抢 GATT（`--live-loop` 假 FAIL 的头号来源）**：WorkBuddy
    常驻 MCP connector 是 `python -m host` + 子 `host.link_worker`；而
    `mcp-client-smoke.py` 会再 `Popen` 一个全新 server + 新 worker。
    WinRT 下同一板子只允许一个进程拿到完整 `...0010` GATT 表，第二个必读
    缓存的 HID-only 表 → `HOGP takeover: agent service missing` 或
    `worker did not become ready`（`resilience.py:48-52` 实测：0 s cooldown
    → 第二个 worker 失败，5 s → 成功）。**与手机配对、固件、代码无关**。
    排障顺序：① 查 `link_status` 若常驻已 `connected/ready`，别反复重跑；
    ② 可逆冻结常驻进程（ctypes `NtSuspendProcess` 对 server+worker，
    stdio 管道保持打开，client 无感）；③ WinRT Radio OFF→ON 刷 GATT 缓存；
    ④ 独占跑 `--live-loop`；⑤ finally `NtResumeProcess` 恢复，常驻自愈
    一次换新 worker pid，自动收敛成单 worker + ready。`stop` 工具**不断开**
    BLE，不能用来让路。此法实测 26/29 → **29/29**。

## 13. 仓库 / 发布

- remote `origin` = `https://github.com/wieszheng/ESP32-Android-AI.git`
  （public），`main` 跟踪 `origin/main`，tag `v0.2.0` 已推送。
- 本地 `git config --local user.name=shwezheng` 与 GitHub 账号 `wieszheng`
  拼写不同：历史 commit 不计入贡献图；要修只影响未来 commit（**不要改写历史**）。
- 密钥 / `client_id.bin` / `pair_key.bin` / `ANDROID_AGENT_HOME` 绝不入库。
  D-0 已把 `docs/p0-6-wake*.json` 的本机绝对路径改成仓库相对路径、
  `docs/regression-2026-11-28.md` 的无线 adb 内网地址脱敏；新增文件不要再引入。
- **发给别人用**：两个必需外部二进制（`adb` / `scrcpy-server-v3.3.1`）在
  `.gitignore` 里，clone 后自己装，`setup-tools.py --download` 自动装这两个。
  **ffmpeg 已不是运行时依赖**（§9）：`find_ffmpeg()` 恒 `None`、`--check`
  报 `skipped`。完整流程见 `docs/QUICKSTART.md`。

## 14. 仍待做

- **真机 `mcp-client-smoke.py --live-loop` 已达 29/29 ✅**（手机重新配对
  + 冻结常驻 connector 独占 GATT 后）：`press_button HOME` 返回
  `homescreen`、动作后 `link_status connected=true phase=ready`。此前几轮
  26/29 / 28/29 的 FAIL **不是接入缺陷**：26/29 是 Windows 蓝牙栈卡死
  （§12b，Radio OFF→ON 修复）；28/29 是 `erase` 清了 Android HOGP bond；
  本轮 26/29 是双 `python -m host` 抢 GATT（见 §12b「双 central」）。
  再补跑 `e6` / `g-stroke` 真机 smoke；E7 的 `--screen-cycle` /
  `--dual-drop` 人工配合段；P0-7 完整 verdict。
- A 级（未拍板）：三个 `Protocol` + `DeviceSession` 统一状态、拆 `Actions`、
  统一坐标域。B 级（产品决策）：Web 工作台（原生静态 JS + SSE，不引 Node）、
  `TaskRunner`（已在 §12b 实现，但它把脑搬进 host；**是否回正到
  「脑在外部 MCP Agent」待拍板**，见 §12b「接入边界」）。
- D-2（未拍板）：18 MiB `tools/p0-captures/` 移出主仓、预编译固件 `.bin`
  + 烧录说明、`docs/platform-support.md`。~~自动装 ffmpeg~~ 已作废：
  ffmpeg 不再是运行时依赖（§9）。
- 工程化可选：`uv.lock` / `requirements.lock`、渐进 `mypy`、ruff 加 `I` / `B`
  规则、真单测 + `pytest-asyncio`。
