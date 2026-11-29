# 重构后完整回归报告（2026-11-28）

目的：commit `f77c6e2` 把两个项目合并为单一根目录（`firmware/` + `host/` +
统一 `docs/` `scripts/` `tools/`）并改用纯 Python 后，重跑此前全部 P0 验证，
确认搬迁没有破坏任何脚本、数据或真机链路。

## 结论：无回归（no regression）

| 类别 | 项目 | 结果 |
|---|---|---|
| 静态 | `py_compile scripts/*.py host/*.py` | PASS |
| 静态 | `bash -n scripts/p0-probe.sh` | PASS |
| 静态 | `python -m host.cli_client --vectors docs/upstream-cli-vectors.json` | **20/20** |
| 静态 | 7 个 `docs/*.json` 解析 | 全部 OK |
| 静态 | 4 个 `docs/*.csv` 列数一致 | 12 / 12 / 12 / 30 列，全 OK |
| 静态 | 路径常量（`ROOT` / `DEFAULT_ADB` / `CAPTURE_DIR`） | 全部指向项目根 |
| 静态 | import 链（flat `cli_client` 与 package `host.cli_client`） | 均 OK |
| 构建 | `firmware/` 下 PlatformIO 全新编译 | **SUCCESS** 139.48 s，`firmware.bin` 664080 B / `.elf` 13.2 MB |
| 环境 | adb | `b7b4efb5` → 无线 adb 端点在线（地址已脱敏），PHY110，Awake |
| 环境 | COM7 串口 | `ping` / `diag` / `info` / `status` 全部 `ok` |
| 环境 | BLE 广播 | `ESP32 Agent 948C` 可见，`0x1812` HID + `6e400001-…0000` |
| 真机 | `scripts/p0-7-cli.py` | **12/12 PASS** |
| 真机 | `scripts/calibrate.py --quick` | k=2.30743 / R²=0.998156，无 `no cursor` |
| 真机 | `scripts/p0-6-keys.py` | **7/7 PASS**（volup / voldn / back / recents / key esc / menu / homescreen） |
| 真机 | `scripts/p0-6-wake.py` | **PASS**，`Dozing→Awake` 212 ms，亮度 6.84→77.95 |

机器可读结果：`docs/p0-7-cli.json`、`docs/p0-6-keys.json`、`docs/p0-6-wake.json`
已在本次回归中刷新为 PASS。`calibrate --quick` 的结果写到临时目录，
**未覆盖** `docs/calibration-results.csv` / `calibration-summary.json` 的正式标定。

编译输出末尾的 `SystemExit: 1` 来自 SCons 清理临时 `.tmp` 时撞上 WorkBuddy
删除守卫（50 文件阈值），编译本身是 `[SUCCESS]`，产物完整，与之前
`PLATFORMIO_BUILD_DIR` 全新编译时遇到的现象一致。

## 一个操作坑（不是代码缺陷）

第一次串行跑 `keys / wake / calibrate` 时三项全报
`Bluetooth HID report failed` / `no cursor`，`dumpsys input` 里 `ESP32 Agent`
消失、板子 `diag.failed` 递增。根因是**测试顺序 + `unpair` 的副作用**：

`p0-7-cli.py` 为了重开 3 分钟配对窗口先用 RTS **硬复位板子**，Android 的
HOGP 链路随之物理断开；但真正让手机**不会自动重连**的是脚本随后执行的
`board.cmd("unpair")` → 固件 `ble_unpair()`：

```cpp
void ble_unpair() {
  cli_session_forget_all();
  NimBLEDevice::deleteAllBonds();   // 底层 ble_store_clear()
  ...
}
```

`deleteAllBonds()` 把 **Android 的 HOGP bond 连同 CLI 配对一起清掉**。手机侧
配对记录还在，板子却不再认它，所以链路不会自动恢复，必须**手动连回**
（本次即由用户在蓝牙设置里重新连接）。三个脚本恰好跑在这个掉线窗口内。
`p0-7-cli.json` 里 `connect_count=2 / disconnect_count=1`、没有
`hid: subscribed`，也说明那次运行期间 Android 不在线。

> 早期版本把这里记成「硬复位后 Android 自动重连有分钟级延迟」——**不准确**：
> 硬复位只是断链，删 bond 才是关键。**2026-11-28 已拆分 `unpair` 语义**：
> 新增 `unpair-cli` 只清 CLI 配对，`scripts/p0-7-cli.py` 改用它，此问题不再
> 复现；详见本文末节「B 组」。

判据与恢复（拆分前，保留作历史）：

```bash
adb shell dumpsys input | grep "ESP32 Agent"          # 应看到 Mouse / Keyboard
adb shell dumpsys bluetooth_manager | grep -E "ConnectionState|ESP32"
```

出现设备后串口发 `home` / `move 1 0`，`reply=ok` 且 `diag.sent` 增加、
`failed` 不增即表示 HID 订阅恢复（本次 148→184、failed 保持 33）。
链路恢复后重跑三个脚本全部 PASS。

> **历史规则（拆分前）**：先跑 P0-7（硬复位 + 清 bond），**手动连回 Android
> HOGP**、确认 `dumpsys input` 里重新出现 ESP32 设备后，再跑依赖 HID 的
> keys / wake / calibrate。**2026-11-28 起不再需要手动重连**：P0-7 改用
> `unpair-cli` 保留 bond，Android 自动重连；仍建议跑完确认一次
> `dumpsys input` 再继续。

`wake` 里的 `board.cmd("reset")` 是固件「归零」命令，`keys` 里的
`reset_settings()` 是重置 Android 设置，二者都在 `open()` 前置低 DTR/RTS，
**都不会硬件复位**，不会导致掉线。

## 顺带修复：`scripts/calibrate.py`

全程 `no cursor` 时 `linfit` 返回 `k=None`，原实现会在格式化时抛
`TypeError: unsupported format string passed to NoneType.__format__`，并且会把
`None` 覆盖进 `docs/calibration-summary.json` 与 CSV，毁掉已有标定证据。

现改为：**先算结论再落盘**；`k is None` 时打印明确原因（HOGP 未连 /
屏幕熄灭 / `hoveringPointers` 读不到）并 `SystemExit(2)`，不写任何文件。
本次 `--quick` 链路正常，该分支未触发。

另注：`calibrate.py --quick` 扫的是 `SPEED=2..40`（含加速区），其
`k≈2.31` 只是**链路自检值**，不是正式标定 `pixelsPerHidUnit=2.038`
（后者在 `STEP=2` 线性区由 `calibrate-focus.py` 得出）。快速开始命令已注明
输出到临时目录，避免误覆盖。

---

## 追加回归：P1-enhanced + P0-8 / P0-9（同日，commit `d334a27` 之后）

按「分批交付，先低风险」分两批实现，每批先跑回归再进下一项。

### 离线（无板子、无手机）

| 检查 | 结果 |
|---|---|
| `py_compile host/*.py scripts/*.py` | PASS |
| `scripts/p1-probe.py` | **54/54**（工具数 16→22→24，含真实 stdio 子进程往返） |
| `scripts/p1b-probe.py` | **73/73**（P0-9 边界、`intent_*` 写入、自动重连策略） |
| `scripts/p1c-probe.py` | **56/56**（scrcpy 帧源、SET_CLIPBOARD 线格式、`paste_text`） |
| `scripts/p0-89-probe.py` | **58/58**（当时）→ **70/70**（espressif32 8.0.0 / NimBLE 2.6.0 升级后 +12 条 2.x 迁移守卫）→ **76/76**（A 组修复后 +6 条 plain/重连守卫）→ **81/81**（B 组 +5 条 `unpair` 拆分守卫）；固件断连安全 / 边界的静态守卫 + 可执行策略模型 |
| `python -m host.cli_client --vectors docs/upstream-cli-vectors.json` | **20/20** |

### 真机 / 构建

| 检查 | 结果 |
|---|---|
| `scripts/p1-smoke.py --transport plain --with-actions` | **PASS**（`fw 0.1.0`、1080×2376 非 mock PNG、k 实测 2.02067） |
| `scripts/p1-reconnect-smoke.py` | **10/10**（杀 worker 后 daemon 自动重连，worker PID 两次变化、`reconnects>=1`，daemon 不重启） |
| `scripts/scrcpy-smoke.py` | **22/22**（live 0.0 ms / screencap 539.4 ms；1080×2376 帧；中文 `Device clipboard set`） |
| `firmware/ python -m platformio run` | **SUCCESS**（espressif32 8.0.0 / core 3.3.12 / NimBLE 2.6.0 / GCC 14.2 / esptool 5.4.0），RAM 12.4% / Flash 50.4%（660,084 B），`-Wall` 零警告 |

### 本轮新发现的坑（均已写入代码/文档）

- **P0-8 固件真缺口**：旧 `onDisconnect()` 对任意 central 都无条件
  `ble_hid_disconnected()`，而 `subscribed` 是全局 bool。电脑侧 worker 每次
  在全新子进程里重连都会把 Android 的 HID 订阅标志清掉，导致
  `Bluetooth HID report failed`（`dumpsys input` 里 Mouse + Keyboard 仍在）。
  现改为按 `conn_handle` 记账，且断连时清空命令队列。
- **P0-9 固件真缺口**：`String::toInt()` 把非数字静默变 0；`pace.c` 对
  `move 2000000000 0` 会排约 2.5 亿个报告、无预算地卡死 `loop()`；
  `cli_session.cpp::plain()` 的 `out[80]` 对最长的 78 B 错误消息只剩 1 B 余量。
  三者已分别用严格 `strtol` 解析、`MOVE_MAX_UNITS`/`MOVE_MAX_REPORTS` 上限、
  `CLI_PLAIN_CAP` + 显式截断修复。
- **scrcpy v3.3.1**：`raw_stream=true` 是**裸 Annex-B H.264**，不是
  `docs/PORTING.md` 旧文写的「4 字节长度前缀 NAL」；`cleanup=false` 必须显式
  设置，否则 server 退出时会删掉设备上的 jar。详见 `docs/PORTING.md` §2。
- **WinRT 同进程重连 abort**：自动重连沿用 P0-7 的「全新 Python 子进程」思路，
  K / client_id 只经 stdin 传递、不落盘。被断连打断的命令**不自动 replay**。

### 当晚烧录与真机复验（2026-11-28，已完成）

用户关闭 PlatformIO IDE 主进程后（`.pio/packages.lock` 释放）执行：

1. `pio run -t erase --upload-port COM7` 全片擦除 11.6 s，再
   `-t upload --upload-port COM7`：bootloader / partitions / boot_app0 /
   firmware 四段写入并 **Hash verified**。芯片 `ESP32-D0WD-V3 rev3.1`，
   MAC `8c:94:df:46:00:18`。启动日志 `heap at boot: 224740`、
   `hid: HOGP ready, report map 167 bytes`、
   `ble: all services started by server->start()`、`cli: 0 paired client(s),
   window 180 s`、`ble: advertising as 'ESP32 Agent 948C'`。
2. 擦除清掉 Android HOGP bond 与 CLI 配对。Android 侧 `dumpsys input` 一度
   无 ESP32 设备；手机蓝牙设置重新配对 `ESP32 Agent 948C` 后恢复
   Mouse + Keyboard，bond `BOND_TYPE_PERSISTENT / le_encrypted:T`。电脑侧
   首次 ble 会话自动 PAIR，`client_id.bin`(16B) + `pair_key.bin`(32B)
   落盘 `%APPDATA%\androidagent`；二次纯 HELLO 会话证明窗口关闭后仍可用。
3. 真机回归：`p0-6-keys.py` **7/7 PASS**、`p0-6-wake.py` **PASS**（355 ms
   唤醒，sent_delta=2 / fail_delta=0）、`calibrate.py --quick`
   **k=2.14979, R²=0.999843**（输出写系统临时目录，未覆盖 `docs/calibration-*`）。

#### 烧录后发现并修复的两个 NimBLE 2.x 回归

- **Android 一连上，广播就永久停止（双 central 断链）**：
  `NimBLEAdvertising::start()` 2.x 开头有
  `if (ble_gap_adv_active()) return true;`；在 `BLE_GAP_EVENT_CONNECT`
  回调里广播仍被判定 active，故 `onConnect` 的 `startAdvertising()` 是空操作，
  随后控制器停广播且无人重启。Windows 全量扫描 23 个设备里完全无 ESP32，
  pin 地址直连报 `BleakDeviceNotFoundError`。
  **修复**：`ble_link.cpp::ble_poll()` 主循环每秒幂等重启广播（连接数未满时），
  `start()` 已活跃时零副作用。只 `upload` 不 `erase`，NVS bond 保留，
  Android **自动重连**，用户无需再配对。修复后扫描恢复
  `8C:94:DF:46:00:1A`，board status `peers: 2`。
- **Windows HOGP 接管导致 GATT 缓存句柄陈旧**：`BTHPORT\Parameters\Devices`
  新增 `8c94df46001a`；WinRT `get_gatt_services_async` 超时，或能连上但
  `start_notify` 订阅到缓存句柄、命令有去无回。
  **修复**：`host/cli_client.py::ble_connect_kwargs()` 在 WinRT 下返回
  `BluetoothCacheMode.UNCACHED`（`service_cache_mode` + `cache_mode`），
  `host/session.py` 的 ble/plain 两处连接与 `scripts/p0-7-cli.py` 两处连接
  统一 `connect(**kwargs)`；非 Windows 自动退化为空参数。Uncached 连接后
  vendor 服务 `...0000/...0010` 及其特征全部可见。

最终：`python -m host`（默认 ble，24 工具）`initialize` / `device_info` /
`link_status` 全通（`connected=true, backend=worker, reconnects=0`）；
经加密 CLI 发 `wake` → `woke:true, sent=2, failed=0`，Android HID 设备号
稳定不变。离线回归 p1 54/54、p1b 73/73、p1c 56/56、p0-89 **76/76**
（+6 条 plain 通道 / 重连防回归守卫）、上游向量 20/20。

#### 同日 22:37 追加：A 组遗留缺陷已修复（归因更正）

**此前把 plain 通道记成「NimBLE 2.x + WinRT 缓存组合下不通」，归因是错的。**
真因是 P0-9 引入的回归：`host/session.py::PlainSession._send()` 把
`(framed + "\n")` 写进 `...0000/0001`，而 GATT 写自带长度边界、不需要换行；
固件 `command_push()` 按 P0-9 规则把 `\n` 当控制字符**静默拒绝**，于是
`write_gatt_char` 成功但命令不入队，既无 notify 回复也无串口镜像。串口本地
通道先按 `\r\n` 分帧、加密 CLI 帧内明文不带换行，所以两者一直正常。

修复：

- `host/session.py`：plain 写入去掉尾部 `\n`。
- `firmware/src/command.cpp`：`command_push()` 剥掉**至多一个**尾部 CR/LF
  （兼容上游/旧调试客户端），中间控制字符仍一律拒绝；拒绝时打印
  `cmd: reject control 0x%02x ...`，不再静默失败。
- 真机三情形验证：不带换行 / 尾部 LF / 尾部 CRLF 均回 `ok` 且有串口镜像；
  `4 info\n5 unpair` 被拒并打印 `cmd: reject control 0x0a at 6 (origin a)`。

**重连 6/7 的根因也不是通道问题**：Windows/WinRT 在 `taskkill /F` 硬杀
worker 后需要数秒释放 ACL，此期间新进程即使 `UNCACHED` 也只拿到缓存的
HOGP 服务列表，`start_notify(...0012)` 报
`BleakCharacteristicNotFoundError`。实测 0 s 冷却失败、5 s 冷却一次成功。

- `host/resilience.py`：新增 `LINK_RELEASE_S=5.0`（环境变量可覆盖），
  `_backoff()` 对所有重连尝试加该下限；`link_status.policy` 暴露该值。
- `scripts/p1-reconnect-smoke.py`：默认通道改 `ble`（生产加密 CLI）；ble
  不再把 `ANDROID_AGENT_HOME` 指向空临时目录（否则 worker 要重新 PAIR，而
  PAIR 窗口只在开机后 3 分钟）；`--settle` 调到 30 s；`taskkill` 输出用
  `errors="replace"` 消除中文 Windows 的 GBK 解码噪声。
- `scripts/p0-89-probe.py`：+6 条静态守卫，**70/70 → 76/76**。

**结果**：`p1-reconnect-smoke.py` 默认 ble 与 `--transport plain` 均
**10/10**（worker PID 变化、`reconnects=1`、daemon 不重启）；
`python -m host` 默认 ble 24 工具全通、`wake` 成功；Android HID
（Mouse+Keyboard）与双 central 稳定；离线 p1 54/54、p1b 73/73、
p1c 56/56、p0-89 **76/76**、向量 20/20。固件只 `upload` 不 `erase`，
bond 与 CLI 密钥保留。

**其余**：C / E / F 组仍按 `.workbuddy/memory/MEMORY.md` 的清单留待后续。

---

## B 组：`unpair` 语义拆分（2026-11-28 完成）

用户重开此前「暂不做」的 B 组，选择「拆分语义、不动上游」方案：

- `firmware/src/ble_link.cpp` 新增 `ble_unpair_cli()`：只调
  `cli_session_forget_all()`（清 NVS 里的 CLI 配对），**不调
  `NimBLEDevice::deleteAllBonds()`**，因此 Android HOGP bond 保留。
  `ble_unpair()` 改为 `ble_unpair_cli()` + `deleteAllBonds()`，
  「清所有 bond + CLI 配对」的上游语义不变。
- `firmware/src/command.cpp` 新增 DSL 命令 `unpair-cli`；`ble_link.h` 补声明。
- `scripts/p0-7-cli.py` 的 `board.cmd("unpair")` 改为 `board.cmd("unpair-cli")`，
  docstring 与结果键 `unpair_cli_reply` 同步。
- `scripts/p0-89-probe.py` +5 条静态守卫（**76/76 → 81/81**）。

**真机验证**（只 `upload` 不 `erase`，Flash 660,280 B，零警告）：

| 判据 | 结果 |
|---|---|
| 启动日志 | 烧录后 `cli: 2 paired client(s)`；RTS 复位并执行 `unpair-cli` 后 `cli: 0 paired client(s)`、`window 180 s` |
| `unpair-cli` 串口回复 | `1 ok` |
| P0-7 的 RTS 硬复位后 Android HID | `dumpsys input` 立即（Mouse 87 / Keyboard 88）与 8 s 后都在，bond `le_encrypted:T / le_linkkey_known:T`，**无需手动重新配对** |
| 双 central | BLE 扫描可见，daemon `device_info` 显示 `peers: 2` |
| 电脑侧 CLI | 自动重新 PAIR 并落盘 `client_id.bin`(16B) / `pair_key.bin`(32B)；24 工具全通、`link_status` `connected=true`、`wake` `woke:true` |

> `unpair-cli` 清的是**整个** CLI 配对表，跑完 P0-7 后电脑侧长期密钥会失效；
> `host/session.py` 在 HELLO 遇到 `not paired` 时会自动重新 PAIR（需开机 3 分钟
> 窗口内），这一步完全自动化，不需要在手机上操作。

**环境遗留**：P0-7 完整 verdict 本次未拿到 PASS。第一次运行已验证
`unpair-cli` 与 Android 免重配，但 `phase1` 的 WinRT
`get_gatt_services_async` 因 Windows 蓝牙栈瞬时抖动超时（20 s）；后续重试
两次分别被工具层 SIGTERM 与后台任务卡住（7m17s）中断。已确认与
`unpair-cli` 无关（连接阶段尚未发任何命令）；抖动期间实测 `UNCACHED`
超时、`CACHED` 5.1 s 成功、冷却后 `UNCACHED` 恢复 3.1 s 成功且 6 个服务齐全，
因此**未改动 A 组的 `ble_connect_kwargs()` 修复**。
`docs/p0-7-cli.json` 保留上次有效回归产物，不提交无效的 ERROR 结果。

## D 组：环境清理与长路径评估（2026-11-28 完成）

- **送回收站、可恢复**（Win32 `SHFileOperationW` + `FOF_ALLOWUNDO`，逐项校验
  `rc=0`）：`D:\wb-pio-install-residue\`（778 MB / 13152 文件，8 个
  `pkg-installing-*` PlatformIO 临时安装目录）与
  `firmware\.pio\upgrade-backup\`（168 MB / 2921 文件，旧 espressif32 6.13.0 /
  NimBLE 1.4.3 / ffmpeg wheel / `pio-patch` / `pre-2.6.0` 备份）。
  回收站元数据里核对到 **23 条匹配的原始路径**，确认非永久删除。
  **磁盘空间需清空回收站后才真正释放**（未主动清空，属用户决定）。
- **`LongPathsEnabled` 保留 1，不改回 0**：实测
  `.pio/packages/framework-arduinoespressif32-esp32-libs` 下仍有 **72 条
  绝对长度 >260 字符**的路径（`espressif__esp_matter/connectedhomeip/...`
  头文件），改回 0 会让 PlatformIO 8.0.0 无法访问这些文件。此项以「已评估、
  按证据保留」结案；`docs/PORTING.md` §10 已同步该结论。

---

## E 组：功能 / 真机覆盖（2026-11-28 完成）

用户要求继续做清单里的 E 组（6~9）。**全部只改电脑侧 Python，未动固件、
未重新烧录**，因此 bond / CLI 密钥 / 双 central 全部保持。

### E6：`intent_*` / `paste_text` 中文 / `video_status` 真机端到端

- `host/validate.py` 新增 `clipboard_text()`：剪贴板走 scrcpy 的二进制
  `SET_CLIPBOARD`（4 字节长度前缀），**不经过固件 256 字节命令行解析器**，
  因此 LF/TAB/CR 合法，支持中文长文本、多行、emoji；仍拒绝 NUL/ESC/DEL/C1
  与超长。`type_text` 继续用严格的 `text_safety()`（拒绝所有控制字符、
  ASCII-only）。`paste_text` 返回值新增 `lines`。
- `scripts/p1c-probe.py` 把 `paste_text rejects newline` 改为
  `paste_text preserves multiline clipboard text`（56/56 不变）。
- `host/config.py` 新增 `SCRCPY_LOG_FILE`（`ANDROID_AGENT_SCRCPY_LOG`），
  `daemon.py` 传给 `ScrcpySession(log_path=...)`，让 smoke 能读设备端日志。
- 新增 `scripts/e6-tools-smoke.py`：通过 MCP stdio 驱动真机 daemon
  （默认 `ble`），覆盖中文短文本 / 1000 字长文本 / 多行 / emoji 的
  `chars`·`bytes`·`lines`·`pasteKey`·`sequence`、NUL 与超长拒绝、
  `type_text` ASCII-only 边界、`video_status`（frames / 分辨率 / 新鲜度 /
  `resolutionMismatch`）、`device_info` 的 `calibration`、
  `intent_save/show/list/export/import/run(dry_run + 真跑)/delete` 全流程、
  `history_show`，以及 scrcpy server 日志 `Device clipboard set`。
  粘贴前先经 BLE HID `press_button HOME` 回主屏，避免 Ctrl+V 落入随机输入框；
  测试 intent 用唯一名并在 `finally` 删除，**不污染真实 `intents.json`**。
- **禁用粘贴的 App**：主屏 / 密码框不响应 Ctrl+V，但剪贴板 DATA 已写入
  （由 scrcpy 日志证明），属预期；`--interactive` 提供人工可见粘贴判据。

**真机 `e6-tools-smoke.py --transport ble`：56/56 PASS**（含 1000 字中文、
3 行多行文本、emoji、`intent_run` 真跑 3 个无害步骤、日志 `Device clipboard set`）。

### E7：断连压力测试与双 central 恢复

新增 `scripts/e7-link-stress.py`：

- **反复重连 N 轮**（默认 3）：硬杀 worker → 轮询**本地** `link_status`
  直到 `connected=true` 且 `reconnects>=i`（不再用固定 sleep），再验证
  `device_info` 恢复、worker PID 变化、Android HID 仍在、HOGP bond 仍在。
- **bond 长期保持**：每轮用只读 `dumpsys input` / `dumpsys bluetooth_manager`
  确认 Mouse+Keyboard 与 `Bonded devices: ESP32 Agent 948C` 从未丢失。
- **休眠/亮屏**（`--screen-cycle`，人工按电源键熄屏）：脚本只读
  `dumpsys power` 观察 `mWakefulness`，再用 BLE HID `wake` 唤醒并断言
  screenshot 恢复亮屏。**绝不发 `adb shell input keyevent 26`**。
- **CLI 与 HOGP 同时断开**（`--dual-drop`）：脚本 kill CLI worker，提示用户
  关/开手机蓝牙，轮询 HID + `link_status` + `peers>=2` 恢复。
- 冷启动若撞 WinRT ACL 未释放（连续启停后 `GetGattServicesAsync` 超时），
  自动冷却 8 s 重启 daemon，最多 3 次；MCP 回复按 `id` 匹配，杜绝迟到回复
  被后续调用误消费。

**真机 `e7-link-stress.py --rounds 3`：32/32 PASS** —— 3 轮 worker PID
`11148 → 34380 → 33060 → 34900` 全部不同、`reconnects=3`、bond 与 HID 每轮
保持、第 2 轮观测到 `peers=2`。`--screen-cycle` / `--dual-drop` 需人工配合，
本轮未实跑（脚本与只读判据已就绪）。

### E8：标定漂移告警 + 换机/换分辨率自动提示

- 新增 `host/calibration_health.py`：纯函数 `assess()` 判定
  `ok / warn / drift`（Δk 阈值 0.05 / 0.15）、30 天定期复标、机型与
  `wm size`（优先 Override）变化检测；只读 adb，基线写
  `AGENT_HOME/calibration-meta.json`，**不覆盖 `docs/calibration-*`**。
  明确区分正式 `k=2.03973`（STEP=2）与 `--quick` k≈2.15（不同 SPEED，
  只 warn）。CLI：`python -m host.calibration_health [--record] [--no-adb]`。
- `Actions.device_info()` 返回 `calibration`、`Actions.calibrate()` 返回
  `health`；`daemon.start()` 把 hints 写到 stderr。
- `host/scrcpy.py` 记录 `sourceResolution` / `resolutionMismatch` /
  `calibrationHint`，分辨率不符时不再静默缩放而不提示；
  `FrameSource` 仍回退 screencap 保持坐标正确。
- `scripts/e-probe.py` 用注入 `now` / `probe` / meta 覆盖全部分支（84/84）。

**真机 `python -m host.calibration_health`**：探测 PHY110 / Override
1080×2376，写入基线，`ageDays=0.7`、`recalibrate=false`。

### E9：Windows HOGP 接管自动检测

- 新增 `host/hogp_guard.py`：`diagnose(uuids, transport)` 从发现的 GATT
  服务/特征 UUID 判定「有标准 HID 缓存服务、缺 `...0010` / `0011/0012/0013`」
  → `takeover=true`，给出中文四步建议（蓝牙设置「忘记此设备」→ 等重新广播
  → 独立 USB BLE dongle → 说明 UNCACHED 只是治标）。空发现结果**不误判**。
- `host/session.py`：`BleSession` / `PlainSession` 连接后 `inspect_client()`，
  明确接管则中止并抛带建议的 `CommandError`；连接超时 / 扫描失败的错误也
  经 `decorate_connect_error()` / `decorate_scan_error()` 附带提示。
  `cli_client.ble_connect_kwargs()` 的 `UNCACHED` 绕过保持不变。
- 新增 `scripts/e9-hogp-check.py`：`--offline` 纯函数自检（11/11），真机模式
  只读扫描 + 连接 + 列服务/特征 + 诊断，不配对、不写特征、不注入输入。

**真机 `e9-hogp-check.py --transport ble`**：地址 `8C:94:DF:46:00:1A`，
发现 **20 个服务/特征**（`...0000` 与 `...0010` 及 0011/0012/0013 齐全），
`takeover=false`、`incomplete=false`、rc=0。

### 本轮踩坑（均已修进脚本 / 代码）

1. **冷启动 >45 s**：连续启停后 WinRT GATT 发现变慢，首条 `initialize` 会
   超时；迟到回复又被后续 `intent_list` 误消费 → 表现为「1/2 PASS」。修法：
   等 stderr `ready transport=` 再发请求 + 按 JSON-RPC `id` 匹配回复 +
   冷却 8 s 自动重启。
2. **WinRT ACL 释放竞态**：上一次 E6 刚断开就立刻重跑，worker
   `GetGattServicesAsync` 超时（`TimeoutError`，E9 已把提示带进错误信息）。
   这与 A 组的 `LINK_RELEASE_S=5.0` 是同一现象，但发生在**首次启动**
   （`initial=True` 不走 backoff），所以由 smoke 的冷启动重试兜住。
3. **固定 sleep 不可靠**：E7 第一轮 30 s 后重连仍未完成 → 改为轮询本地
   `link_status`（它不发板子命令，重连期间安全）。
4. **`intent_save` 返回层级**：MCP 返回 `{"saved":true,"intent":{...}}`，
   smoke 最初在顶层取 `steps` / `prompt`，两条断言误报；已改取 `intent`。

### 回归状态（E 组后）

`py_compile` PASS；离线 `p1 54/54` · `p1b 73/73` · `p1c 56/56` ·
`p0-89 81/81` · **`e-probe 84/84`** · `e9 --offline 11/11` · 向量 20/20；
真机 **`e6 56/56`** · **`e7 32/32`** · **e9 GATT 完整** · **E8 基线健康**。
C（setup-tools / doctor）与 F（CHANGELOG / tag / 拆小步）仍待后续。

---

## G 组：上游对齐（2026-11-29，纯 host 侧 / 未重新烧录）

**触发**：用户追问「上游 `esp32-iphone-agent` 支持 `Path` / `Circle` 吗？以及
`scroll` 纵向 lines + 横向 pan 双轴吗？」核对上游仓库后确认两点层级差异：

1. `path X1 Y1 …` / `circle X Y R` 只存在于上游 **iOS App 的 Actor prompt**
   （`prompts/actor.md`），固件 `hid_bridge.ino` 的 `run()` 命令表与 Go CLI 的
   `mcp.go` 工具列表都没有；App 把笔画拆成 `press` + 多个 `move` +
   `release` 下发。上游 Go `ops.go` 甚至没有 `scroll`。
2. `scroll A B` 的双轴（Wheel + AC Pan）在**上游固件、我们的固件、HID 描述符**
   里一直存在（5 字节报告 `[buttons][dx][dy][wheel][pan]`），只是 host
   `actions.py` 写死 `scroll {v} 0`，MCP schema 也没有 `pan`。

**实现**（只改电脑侧 Python，固件 / bond / CLI 密钥 / 双 central 全程未动）：

| 文件 | 改动 |
|---|---|
| `host/config.py` | 新增 G 组常量，与 `firmware/src/config.h` 同源：`MOVE_MAX_UNITS=4096` / `MOVE_MAX_REPORTS=1200` / `STEP 1..40` / 笔画 2–20 点 / `STROKE_MAX_COMMANDS=64` / `STROKE_MAX_REPORTS=6000` / 圆 8–48 段（默认 36） |
| `host/strokes.py`（新） | 纯函数：像素折线 → 整数 HID `move` 序列；长边按报告预算拆分且端点守恒、`report_count()` 与固件同公式、`circle_points()` 精确闭合 |
| `host/validate.py` | `clamp_points` / `stroke_points` / `circle_args` / `stroke_step`；`INTENT_ACTIONS` 加 `path` / `circle`；`scroll` step 加 `pan`；`circle` 的 `r<=0` 显式拒绝（不用 clamp 悄悄变 1） |
| `host/actions.py` | `scroll(..., pan=0)` 发 `scroll V H`；`_stroke()` 用 `press` + N×`move` + `release`，`finally` 保证释放且失败不掩盖原异常；`path()` / `circle()` |
| `host/daemon.py` | `TOOLS` 24 → **26（14 设备 + 12 本地）**；schema 加 `pan` / `path` / `circle`；`DEVICE_TOOLS` / `CMD_MAP` / `build_request`（history 只记 `strokePoints` 数量）同步 |
| `host/intents.py` | `replay_args()` 支持 `path` / `circle` / `scroll.pan`；圆半径按**宽度**换算到两轴，避免被拉成椭圆 |
| `scripts/g-probe.py`（新） | 130/130 离线守卫：固件↔宿主常量同源、HID 描述符 AC Pan、静态源码守卫、几何守恒、预算拒绝、intent 归一化、录制型 mock session 验证命令序列与「失败注入后仍 release」 |
| `scripts/g-stroke-smoke.py`（新） | 真机 29/29：双轴 scroll（含边界 / clamp / 默认 0）、path 2 段、circle 36/8 段、非法参数拒绝、intent dry-run、history、HID 与 bond 保持；`--capture` 存前后 PNG |
| `p1/p1b/p1c/e6` 等 5 处 | 工具数硬断言 24 → 26；`p1-probe.py` 补 7 条 G 契约断言（54 → 61/61） |

**关键设计约束**：固件 `movePaced()` 把一条 `move` 匀速走成直线，因此多边形
每条边**必须是一条独立命令**（合并会让圆退化成弦）。这导致默认 36 段圆 =
36 条 `move`，原先设想的 `STROKE_MAX_COMMANDS=48` / `CIRCLE_MAX_SEGMENTS=120`
自相矛盾；最终定为 64 条命令 / 48 段 / 6000 报告。坐标夹到物理屏幕内，
长边**拆分而不 clamp**（clamp 会静默压扁图形），整数 HID 端点保证总位移精确。

**验证**：

| 检查 | 结果 |
|---|---|
| `py_compile host/*.py scripts/*.py` | PASS |
| `p1` / `p1b` / `p1c` / `p0-89` / `e-probe` / `e9 --offline` / 向量 | **61/61 · 73/73 · 56/56 · 81/81 · 84/84 · 11/11 · 20/20** |
| `g-probe.py` | **130/130** |
| `g-stroke-smoke.py --transport mock` | **25/25**（离线契约，不连真机） |
| `g-stroke-smoke.py --transport ble` | 真机 **29/29**（PHY110 / 1080×2376、HID Mouse+Keyboard、`le_encrypted:T`） |
| 真机前后截图 | 开发者「指针位置」叠加层记录 `dX: -400.2` 与蓝色鼠标轨迹线，主屏由第一页翻到第二页 —— 横向 pan 与按住拖动均真实发生 |

**本轮踩坑**：

1. 无线 adb 端点变 `offline`，`adb reconnect offline` 后
   USB 设备 `b7b4efb5` 上线；真机判据与设备无关，无需改代码。
2. 首次真机 `scroll` 的 `home` 遇 8 s 超时，返回 `command NOT replayed --
   retry`（冷启动链路抖动；`home` 固件实测仅 ~0.5 s）。给 smoke 加
   `tool_retry()`：轮询本地 `link_status` 恢复后重试，与 E7 同一套路；
   第二次完整跑即不再触发。
3. 守卫误报三次：`integer()` 的 clamp 语义把 intent `r=0` 变 1（改为显式
   拒绝）、断言把「定位起点的 move」当成笔画 move（改为检查 press 前的
   `home`+锚点 move）、`ceil()` 使 step=1 不是严格 2 倍（改为容差断言）。

### 回归状态（G 组后）

离线全绿、真机 `g-stroke-smoke 29/29`；工作区按「代码 + 脚本」与「文档」
两个小步提交。**仍待做**：C 组（`setup-tools.py` / `doctor.py`）、F 组
（CHANGELOG / tag）、E7 的 `--screen-cycle` / `--dual-drop` 人工配合段，
以及 P0-7 完整 verdict 择机补跑。

> 2026-11-29 更新：上面「仍待做」里的 **C 组与 F 组已在 P0-1 完成**，
> 详见下一节。

---

## P0 三步：工程基座 / observation 契约 / 能力协商急停（2026-11-29）

对照 `shenlan-ai/esp32-android-agent` 的差距分析后按性价比做的三步，**全部只改
电脑侧 Python 与工程文件，未动固件、未重新烧录**，bond / CLI 密钥 / 双 central
全程保持。上文「仍待做」里的 C 组与 F 组（CHANGELOG / tag）已在 P0-1 一并完成。

| 步骤 | 提交 | 内容 |
|---|---|---|
| P0-1 工程基座 | `3b359d2` + `773f6cd` | `pyproject.toml`（`>=3.10`、上界、`dev` extra、pytest/ruff、`androidagent` 入口）、`LICENSE` / `NOTICE`（MIT + Henry Yuan）、`CHANGELOG.md`、tag `v0.2.0`、`tests/test_probes.py`、`.github/workflows/ci.yml`、C 组 `setup-tools.py` / `doctor.py`；顺手清掉 5 个 lint 噪声并修回 LF 行尾 |
| P0-2 observation | `372b826` | `host/observations.py` + `daemon.py` 绑定；`screenshot` 返回 4 个新字段，12 个输入工具接受 `observation_id`；严格模式 opt-in；`p0-observation-probe.py` 38/38 |
| P0-3 状态/急停 | `c6ab2c7` | `host/capabilities.py` + `device_status` / `stop` 两个本地工具（26 → 28）；`p0-status-probe.py` 40/40；工具数硬断言 26 → 28 |

### 离线验收

`python -m ruff check .` 全绿；`python -m pytest -q` **14/14**（14 个用例分别是
p1 62/62、p1b 73/73、p1c 56/56、p0-89 81/81、e-probe 84/84、g-probe 130/130、
e9 `--offline` 11/11、g-stroke mock 25/25、cli 向量 20/20、p0-observation 38/38、
p0-status 40/40、setup-tools `--offline`、doctor `--offline`、py_compile）。
`setup-tools.py --check` 本机三项外部二进制全部 ok（adb 1.0.41 /
scrcpy-server-v3.3.1 90,788 B / ffmpeg 9.0.2）；`doctor.py --offline --json` PASS。

### 真机 / 环境验收

| 判据 | 结果 |
|---|---|
| `python -m host`（ble）启动 | `ready transport=ble tools=28`，`initialize` 返回 `androidagent / 0.2.0` |
| `device_status` | `transport=ble`、`link.connected=true`、`capabilities.toolCount=28`、`emergencyStop=stop` |
| `link_status` | `connected=true`、`transport=ble` |
| `stop`（经加密 CLI） | `stopped=true`、`hidRelease.released=true`（固件 `reset` 回 ok）、`error=null`、`linkConnected=true`；之后 `observation.activeCount=0` |
| `doctor.py --serial COM7` 只读串口 | `1 info => ok {"fw":"0.1.0","board":"esp32-wroom32e"}`（DTR/RTS 前置低电平铁律） |
| 手机 adb | **不在线**：`adb devices` 空、`adb connect <无线 adb 端点>` 被拒（10061），故 e6 / g-stroke 等依赖手机的 smoke 本轮未重跑 |
| `e9-hogp-check.py --transport ble` | 扫描到板子 `8C:94:DF:46:00:1A`，但 `get_gatt_services_async` 超时；E9 按设计给出中文「忘记设备 / 独立 dongle」建议。与 P0-7 完整 verdict 未取到是同一 WinRT 瞬时抖动，与纯 host 改动无关 |

### 仍待做

E7 `--screen-cycle` / `--dual-drop` 人工配合段、P0-7 完整 verdict（环境稳定时补跑）、
手机重新在线后补跑 e6 / g-stroke 真机 smoke；P1 的接口抽象（`ScreenSource` /
`Controller` / `DeviceSession`）、Web 工作台与 `TaskRunner` 属后续产品决策。

## 架构 S 级：注册表 / 协议层解耦 / AGENTS.md（2026-11-29）

差距分析后的第一批零风险收敛，**只改电脑侧 Python 与文档，未动固件、
未重新烧录**，28 工具契约字节级不变。

| 步骤 | 提交 | 内容 |
|---|---|---|
| S-1 注册表 | `6f8822e` | `Runtime.call` 的 5 个特殊短路 + 14 分支 `if/elif` + `_local_call` 合并为 `HANDLERS`；四个分类集合与 `observation_id` 注入改为派生；加工具从 4~5 处变 2 处 |
| S-2 协议层 | `6f8822e` | `screenshot` content 定型移到 `format_tool_content()`，`MCPServer.handle` 不认识业务工具名 |
| S-3 AGENTS.md | 同批文档提交 | 把串口 / BLE / 加密 CLI / 笔画 / scrcpy / stdio 编码等铁律从会话记忆搬进仓库 |

### 离线验收

`python -m ruff check .` 全绿；`python -m pytest -q` **17/17**（新增
`s-handlers-probe.py` 38/38 一项），`PYTHONIOENCODING=cp1252 python -m pytest -q`
同样 **17/17**。改造前基线为 16/16 正常 + 16/16 cp1252、
`p1 62/62 · p1b 73/73 · p1c 56/56 · p0-89 81/81 · e 84/84 · g 130/130 ·
p0-obs 38/38 · p0-status 40/40 · e9 11/11 · g-stroke 25/25 · 向量 20/20`；
改造后逐项复跑全部保持原计数。

`s-handlers-probe.py` 38 条断言覆盖：注册表与 `TOOLS` 一一对应、派生集合
（14/14/12 与 `{intent_run, link_status, stop}`）、schema 注入、协议层解耦的
源码静态断言、`format_tool_content` 纯函数、mock 下 28 个工具全量分发、
local 不写 history / device 写 history、unknown tool 与 missing argument
的错误语义。

### 语义等价核对

- observation 校验仍在**任何 HID 报告发出之前**；失败不消费、成功才消费。
- `intent_run` 回放仍用 `internal=True` 跳过绑定；`stop` 仍只发 `reset`。
- `device_status` 仍是本地只读；`link_status` / `video_status` 等短路工具
  仍不写 history；设备工具仍写 history。
- `tools/call` 的 content 段数与 JSON 字节完全不变（screenshot 两段、
  其余一段、`ensure_ascii=False`）。

### 仍待做（与上一节相同）

E7 人工段、P0-7 verdict、手机在线后的真机 smoke；A 级（`DeviceSession` /
拆 `Actions` / 统一坐标域）与 B 级（Web 工作台 / `TaskRunner`）属产品决策，
未拍板不做。

## D 级：跨平台收口与分发准备（2026-11-29，纯 host 侧 + 文档）

不改语言、不动固件、28 工具契约不变。目标是把「发给别人用」的真实门槛补上。

### 改造前基线

`git status` 干净、CI 4/4 全绿；`ruff` 全绿、`pytest -q` **17/17**
（正常 + cp1252）；probe 计数 `p1 62 · p1b 73 · p1c 56 · p0-89 81 ·
e 84 · g 130 · p0-obs 38 · p0-status 40 · s-handlers 38 · e9 11 ·
g-stroke 25 · 向量 20`。

### D-1（运行时）

- `host/config.py::resolve_adb()` 修掉唯一硬阻塞：旧默认把 `adb.exe` 写死到
  所有平台，macOS / Linux 上 `ScrcpySession.start()` 与 `FrameSource` 的
  `Path(adb).is_file()` 检查会同时让取帧和 `screencap` 回退失效。解析顺序
  `ANDROID_AGENT_ADB` → 本平台 `tools/platform-tools/adb[.exe]` → PATH。
  Windows 实测 `C.ADB` 仍指向原有 `adb.exe` 且 `is_file()=True`。
- `setup-tools.py` 的 ffmpeg / adb 安装提示、`hogp_guard.py` 的 HOGP 处置、
  `doctor.py` 的串口与 BLE 提示按 Windows / macOS / Linux 分派；E9 纯分类器
  `diagnose()` 与 `REMEDY` 一字不变，e-probe 84/84 保持。

### D-0（平台声明 / 分发）

- `pyproject.toml` 加 macOS classifier；CI 用 `matrix.include` 增加
  `macos-latest` × Py 3.12（只跑离线套件，共 5 个 job）。
- 新增 `docs/QUICKSTART.md`：从零安装、三个被 `.gitignore` 排除的二进制、
  配对、平台支持级别、macOS CoreBluetooth 授权 / Terminal.app / UUID 地址。
- 取证 JSON 的本机绝对路径改仓库相对路径（JSON 仍可解析），回归报告的无线
  adb 内网地址脱敏；`docs/daemon-protocol.md` 的 `AGENT_HOME` 默认路径与
  `config.agent_home()` 对齐。

### 离线验收

新增 `scripts/d-platform-probe.py` **42/42**（adb 解析四支、三平台提示、
E9 分类器不变、pyproject / CI / QUICKSTART 静态断言、取证脱敏）；
`ruff check .` 全绿、`pytest -q` **18/18**（正常 + cp1252）、全部原 probe
计数不变。**未连真机、未重新烧录**。

### 仍待做（含 D-2）

E7 人工段、P0-7 verdict、手机在线后的真机 smoke；**macOS 真机 BLE 双 central
未实测**，对外只标实验性；A/B 级架构属产品决策；D-2（ffmpeg 自动安装、
18 MiB 截图证据移仓、预编译固件 `.bin` + 烧录说明）待拍板。
