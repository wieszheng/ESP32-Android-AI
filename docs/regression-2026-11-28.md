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
| 环境 | adb | `b7b4efb5` → `192.168.1.102:5555` 在线，PHY110，Awake |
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
