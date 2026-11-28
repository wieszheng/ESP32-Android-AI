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
消失、板子 `diag.failed` 递增。根因是**测试顺序**：

`p0-7-cli.py` 为了重开 3 分钟配对窗口会用 RTS **硬复位板子**，Android 的
HOGP 链路随之断开；Android 虽会自动重连，但有分钟级延迟（本次 10:39:44 才
回到 `STATE_CONNECTED`）。三个脚本恰好跑在这个掉线窗口内。

判据与恢复：

```bash
adb shell dumpsys input | grep "ESP32 Agent"          # 应看到 Mouse / Keyboard
adb shell dumpsys bluetooth_manager | grep -E "ConnectionState|ESP32"
```

出现设备后串口发 `home` / `move 1 0`，`reply=ok` 且 `diag.sent` 增加、
`failed` 不增即表示 HID 订阅恢复（本次 148→184、failed 保持 33）。
链路恢复后重跑三个脚本全部 PASS。

> **规则**：先跑 P0-7（会复位），等 Android 自动重连、确认 `dumpsys input`
> 里重新出现 ESP32 设备后，再跑依赖 HID 的 keys / wake / calibrate。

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
