# 协议说明

`6e400001-a9e8-4b1b-9c39-6d6f8a3c` + 4 位后缀。UUID 与上游
[ble-protocol.md](upstream-ble-protocol.md) / [cli-protocol.md](upstream-cli-protocol.md)
完全一致，因此 `esp32agent` CLI 的发现逻辑无需改动。

## 1. GATT

设备名 `ESP32 Agent XXXX`（XXXX = eFuse MAC 低 2 字节 hex）。广播携带
`0x1812`(HOGP) / `0x180F`(Battery) / `...0000` / `...0010` 四个 service UUID。
单广播身份——上游需要轮换两套地址，是因为 iOS App 与 CLI 争抢手机；本项目
只有电脑侧一个主控，不需要。

### Service `...0000`（明文，调试与自写客户端）

| Characteristic | 后缀 | 属性 | 用途 |
|---|---|---|---|
| `cmd` | `0001` | write, write-no-rsp | 一行 `<id> <command>`，UTF-8，≤ 256 B |
| `reply` | `0002` | notify | `<id> ok` / `<id> err <原因>` |
| `status` | `0003` | notify, read | 每秒一条 JSON 心跳 |

不带 `WRITE_ENC`（上游带），方便在未配对时用任意 BLE 工具调试。

> **写入不要带换行**：GATT 特征写自带长度边界，`0001` 的值就是完整的
> `<id> <command>`。固件 `command_push()` 会剥掉**至多一个**尾部 `CR`/`LF`
> （兼容上游/旧调试客户端），但命令中间的任何控制字符（含 `\n`）一律拒绝，
> 并打印 `cmd: reject control ...`。串口调试通道由本地按 `\r`/`\n` 分行后
> 再入队，两者语义不同。`host/session.py::PlainSession` 曾因追加 `\n` 让整条
> 命令被静默丢弃，2026-11-28 已修复（见 `docs/regression-2026-11-28.md`）。

### 串口调试通道（`DEBUG_SERIAL=1`）

`pio device monitor`（115200 8N1）里输入一行 `<id> <command>`，会进入与
`cmd` 特征完全相同的 `command_push(CMD_ORIGIN_PLAIN, ...)` 队列；回复在发往
BLE 的同时回显到串口。用于桌面系统接管 HOGP、GATT 客户端看不到厂商服务时
验证命令 DSL 与 HID 报告。串行输入按 `\r`/`\n` 分行，超过 `CMD_MAX`(256 B)
的行整条丢弃。编译期关掉 `DEBUG_SERIAL` 即移除该通道（同时关掉日志）。

### Service `...0010`（上游 CLI 加密通道）

| Characteristic | 后缀 | 属性 | 用途 |
|---|---|---|---|
| `cli_in` | `0011` | write | 帧；长 write 走这里 |
| `cli_in_nr` | `0013` | write-no-rsp | 帧能塞进一个 MTU 时走这里 |
| `cli_out` | `0012` | notify | 板子 → 电脑的帧 |

帧格式 `[type u8][body]`：

| type | 方向 | body |
|---|---|---|
| `0x01` PAIR | → | `c_pub[32] client_id[16]` |
| `0x81` PAIRED | ← | `b_pub[32] board_id[6] mac[16]` |
| `0x02` HELLO | → | `client_id[16] c_nonce[16]` |
| `0x82` WELCOME | ← | `b_nonce[16] board_id[6] mac[16]` |
| `0x10` DATA | ↔ | `ctr u32 LE, ciphertext, tag[12]` |
| `0xE0` ERROR | ← | UTF-8 原因（会话建立前，明文） |

密钥派生、nonce 构造、AAD、计数器防重放**逐字复用上游 `cli_proto.c`**：

```
shared = X25519(b_priv, c_pub)
K      = HKDF-SHA256(shared, "esp32agent-pair-v1", c_pub||b_pub, 32)
okm    = HKDF-SHA256(K, c_nonce||b_nonce, "esp32agent-session-v1", 32)
k_c2b  = okm[0:16]   k_b2c = okm[16:32]      # AES-128-GCM
nonce  = stream || 7 zero bytes || ctr u32 LE  # 'C' / 'B'
aad    = 前 5 字节 (type + ctr)
```

`C` 流明文 = `'c'` + 一条命令行（与 `cmd` 完全相同的 DSL）。
`B` 流明文 = `'r'` + 回复行，或 `'s'` + status JSON。

**与上游的差异**：无 `0x11` VIDEO / `0x12` AUDIO 流（眼睛在 scrcpy）；
无 Wi-Fi/TCP 7202 链路；无 `owner`/`busy`/`link` 状态位；配对存 NVS `cli`
命名空间，最多 4 个客户端，开机 3 分钟配对窗口。`pair` 只允许在窗口内，
`unpair` 清空。配对窗口只约束 PAIR，不约束 HELLO；窗口关闭后重连仍可建立会话。

**多 central 并存（P0-7 修复）**：NimBLE 连接后默认停止广播，Android 占着 HOGP
链路时电脑侧 CLI 会连不上 `...0010`。`src/ble_link.cpp` 的 `ServerCb::onConnect`
在连接数未满 `CONFIG_BT_NIMBLE_MAX_CONNECTIONS`（3）时重新 `startAdvertising()`，
保证 HID 与 CLI 两个 central 可同时在线。广播数据因 31 字节限制只放得下
`0x1812` / `0x180F` / `...0000`，`...0010` 靠连接后服务发现拿到，与上游一致。

**断连归属（P0-8 修复）**：`ServerCb::onDisconnect(srv, desc)` 用
`desc->conn_handle` 判断走的是哪个 central。电脑侧 CLI / 明文 central 断开
只重置应用层 CLI 会话，**不动 Android 的 HID 订阅**；只有 HOGP 订阅者离开
（`ble_hid_peer_disconnected()` 返回 true）或已无 central 时才释放按键与鼠标
状态。任意断连都会 `command_on_disconnect()` 清空命令队列、取消定时按住并
递增 link generation。修复前每次电脑侧 worker 重连都会清掉全局 `subscribed`，
导致后续报告全部 `Bluetooth HID report failed`。

> **`unpair` 副作用与 `unpair-cli`（2026-11-28 已拆分）**：`ble_unpair()` =
> `ble_unpair_cli()` + `NimBLEDevice::deleteAllBonds()`（底层 `ble_store_clear()`），
> 会**连 Android 的 HOGP bond 一起清掉**，手机侧配对记录还在但板子不认，不会
> 自动重连、必须手动连回。`ble_unpair_cli()` 只调 `cli_session_forget_all()`，
> **保留 bond**，专供回归脚本使用。`scripts/p0-7-cli.py` 已改用 `unpair-cli`，
> 跑完后 Android 凭 bond 自动重连，无需手动配对；只有显式发 `unpair` 才需重配。

## 2. 命令 DSL

一行 `<十进制id> <command> [args]`。回复必然回显同一个 id，且**只回给发起方**
（`...0000` → `reply`，`...0010` → `cli_out`）。所有动作均为 BLE HID 硬件级输入，
不使用 `adb input`。

### 指针

| 命令 | 行为 |
|---|---|
| `home` | 25 × `move(-127, 0)` + 10 × `move(0, -127)`，间隔 4 ms。把相对指针归到左上角 |
| `move DX DY [SPEED]` | 匀速相对移动。用上游 `pace.c`（PACE_VERSION 3）：把向量切成每帧固定 SPEED 的报告，余数累加保证总和精确。**SPEED 默认 2**（`STEP=2` / `STEP_MS=8` → 250 单位/s，低于 Android `lowThreshold=500`，保持 `scale=1.0`），范围 1–40。实测 `pixelsPerHidUnit=2.038`，见 [calibration.md](calibration.md) |
| `flick DX DY [SPEED]` | `press` → `move` → `release`，无停顿 |
| `scroll V H` | 垂直 / 水平滚轮，各 -127…127 |
| `press` / `release` / `click` | 左键；`click` 按住 60 ms |
| `press_for MS` | 按住左键，1–60000 ms 后自动松开；丢失 `release` 不会留下按住状态 |
| `reset` | 释放所有鼠标键、修饰键、consumer 控制。可安全重试 |

> **为什么必须匀速**：Android 对蓝牙鼠标有指针加速曲线，报告速度变化会导致
> 位移与校准时的直线距离不一致。上游 2026-11-06 的 PACE v3 就是为解决这个问题。
> 电脑侧 `host/pointer.py` 用观测到的落点在线拟合 `pixelsPerHidUnit`。
>
> **P0-9 参数边界（2026-11-28 加固）**：所有数值参数用 `strtol` 严格解析，
> 非数字 token（旧 `String::toInt()` 会静默变 0）直接回
> `err bad numeric argument`。`move` / `flick` 的 DX/DY 绝对值 ≤ 4096，
> 且 `pace.c` 生成的报告数 ≤ 1200（防止 `move 2000000000 0` 把 `loop()`
> 卡死）；`scroll` 为 −127…127；`press_for` 为 1–60000；`result` 为 0…2147483647。
> `flick` 在参数校验通过后才按下鼠标，非法参数不会退化成一次点击。
> 命令行本身拒绝控制字符与 ≥256 字节的输入。电脑侧 `host/validate.py`
> 在发往固件前做同源校验。
>
> **G 组（2026-11-29）：`path` / `circle` 不是固件命令**。上游
> `esp32-iphone-agent` 的 `path X1 Y1 …` / `circle X Y R` 只出现在 iOS App 的
> Actor prompt 中，固件 `run()` 命令表没有它们，直接下发会回
> `err unknown command`。电脑侧 `host/strokes.py` 把像素折线 / 圆离散为
> `press` → 若干条 `move DX DY [SPEED]` → `release`：每条多边形边必须是一条
> 独立 `move`（`movePaced()` 把单条 move 匀速走成直线，合并相邻边会把圆退化
> 成弦）；长边按上面的 1200 报告 / 4096 单位上限拆分，整数端点保证总位移守恒；
> `press` / `release` 在 `try/finally` 配对，链路断开由固件 P0-8 兜底释放。
> `scroll V H` 的两个参数也自此在 MCP 层完整暴露（`amount` 纵向 +
> `pan` 横向）。固件无需改动、无需重新烧录。

### 键盘

| 命令 | 行为 |
|---|---|
| `type TEXT` | 逐字节 ASCII（US 布局），每字符 keydown 8 ms + keyup 8 ms。4 s 预算，超时回 `err typed N of M: budget`；report 失败回 `err typed N of M: report`。客户端应分块发送 |
| `key COMBO` | `+` 连接修饰键与主键：`ctrl+c`、`shift+a`、`alt+tab`、`gui+l`。单字符 `a`-`z` / `A`-`Z` / `0`-`9` 直接支持，大写自动加 Shift |
| `key` 键名 | `enter` `esc` `tab` `space` `backspace` `del` `home` `end` `pgup` `pgdn` `left` `right` `up` `down` `menu` `insert` `capslock` `f1`–`f12`，以及 `` ` - = [ ] \ ; ' , . / ``；`back` = ESC（**仅键名别名，不是返回键**，见下方 Android 专用表） |

HID 键盘本身只有 ASCII，`type` / `key` 命令不处理 Unicode。**中文/Unicode 已由电脑侧实现**：`host/actions.py::paste_text` 通过 scrcpy control channel 的 `SET_CLIPBOARD`（type 9，`paste=0`，只写剪贴板数据）把 UTF-8 文本送进手机，再由固件 `key ctrl+v` 走 BLE HID 完成粘贴；adb/scrcpy 不注入任何输入事件。见根 README 与 `host/README.md`。

### Android 专用

在 OPPO Find X7 Ultra / ColorOS 16 / Android 16 上逐键实测通过；原始证据见
`docs/p0-6-keys.json`、截图 `tools/p0-captures/p0-6-composite.png`，
结论见 [p0-findings.md](p0-findings.md) 的 P0-6 节。

| 命令 | HID 语义 | Linux `EV_KEY` | Android 框架层 | 实测 |
|---|---|---|---|---|
| `homescreen` | Consumer `AC Home` `0x0223` | `KEY_HOMEPAGE` (172) | `KeyEvent scanCode=172` → HOME | ✅ 回桌面 |
| `back` | Consumer `AC Back` `0x0224` | `KEY_BACK` (158) | `KEY_GESTURE_TYPE_BACK` | ✅ 返回上一页 |
| `recents` | Keyboard `Alt+Tab` | `KEY_LEFTALT` + `KEY_TAB` | `KEY_GESTURE_TYPE_RECENT_APPS_SWITCHER` | ✅ 打开最近任务卡片 |
| `volup` / `voldn` | Consumer `0xE9` / `0xEA` | `KEY_VOLUMEUP` / `KEY_VOLUMEDOWN` | `KEY_GESTURE_TYPE_VOLUME_UP/DOWN` | ✅ `STREAM_MUSIC streamVolume` ±10 |
| `mute` | Consumer `0xE2` | — | — | 未单独测（同 Consumer 通道） |
| `menu` | Keyboard Application `0x65` | `KEY_COMPOSE` (127) → `Generic.kl` `key 127 MENU` | 无 | ⚠️ 键已送达，设置首页无菜单故无可见行为 |
| `playpause` | Consumer `0x00CD` | — | — | 未单独测 |
| `wake` | Mouse `REL_X +1` → `REL_X -1`（间隔 `WAKE_GAP_MS=20`，净零） | `EV_REL REL_X 1` → `EV_REL REL_X ffffffff` | `mWakefulness Dozing→Awake`、`Display State ON`、`mLastWakeTime` 更新 | ✅ 熄屏唤醒，约 235 ms |

> **`wake` 不能发零位移报告**：Linux `hid-input` 会直接丢弃全零相对报告，
> `getevent -l` 看不到任何 `EV_REL`，框架层自然不会走 `wakeUp`（修复前 FAIL
> 见 `docs/p0-6-wake-before-fix.json`）。实测任何**非零相对位移**或**非音量按键**
> 都能唤醒（`docs/p0-6-wake-alts.json`）：`move 1 0`、`scroll 1 0`、`click`、
> `key space`、`key esc`、`back`、`homescreen` 全部 PASS，唯独 `volup` 不行
> （AOSP 音量键不是 wake key，且熄屏时连音量都没改）。`+1/-1` 净零对是唯一
> 「唤醒但不点击、不导航、指针不残留位移」的方案；两次报告间隔 20 ms 是为了
> 防止 HID 传输把它们合并成一次零位移同步。修复后复测 PASS 见
> `docs/p0-6-wake.json`。

> **`key esc` 不是返回键**：`key esc`（以及键名别名 `key back`）发 `KEY_ESC`，
> 在 ColorOS 16 上被解释为 `KEY_GESTURE_TYPE_CLOSE_ALL_DIALOGS`（关闭对话框），
> 实测不会返回上一页。返回请用 `back`（Consumer AC Back）。
> **判定 `recents` 不能只看 `mCurrentFocus`**：Overview 窗口归属 Launcher，
> 焦点名与「回桌面」完全相同；应看 `dumpsys input` 的
> `KEY_GESTURE_TYPE_RECENT_APPS_SWITCHER` 或截图里的任务卡片。

### 诊断与幂等

| 命令 | 回复 |
|---|---|
| `ping` | `ok` |
| `pace` | `ok 3`（让客户端知道 pacing 算法版本） |
| `info` | `ok {"fw":"0.1.0","board":"esp32-wroom32e"}` |
| `heap` | `ok <free heap bytes>` |
| `diag` | `ok {"sent":…,"failed":…,"maxMs":…}` HID 报告计数 |
| `status` | `ok`，并立即推一条 status |
| `result ID` | `ok <id> <body>`，从最近 8 条回复中查；未知回 `err unknown id N` |
| `unpair-cli` | `ok`，只清 NVS 里的 CLI 配对，**保留 Android HOGP bond** |
| `unpair` | `ok`，清除所有 bond 与 NVS 配对（上游语义） |

**`result ID` 是重要的可靠性契约**：BLE notify 可能丢，重发一个 `tap` 会导致
重复点击。客户端在 reply 超时时应先 `result <id>` 查询，而不是重发动作。

所有命令若中途 HID report 发送失败，回复会覆盖为 `err Bluetooth HID report failed`
（除非是 `err typed …`，它已经报告了进度），并由 `ble_hid_poll()` 异步补发全零报告
释放按键。

## 3. status JSON（每秒）

```json
{"up":123456,"heap":81234,"rst":"power-on","fw":"0.1.0","board":"esp32-wroom32e",
 "hid":1,"cmd":12,"err":0,"rpt":123,"fail":0,"maxMs":3,
 "mtu":247,"peers":1,"cli":1,"pair":172}
```

| 字段 | 含义 |
|---|---|
| `up` / `heap` | 开机毫秒 / 空闲堆（无 PSRAM，重点观察） |
| `rst` | `power-on` / `brownout` / `watchdog` / `crash` / `software` / `deepsleep` / `other` |
| `hid` | 有 central 订阅了 HID input report |
| `cmd` / `err` | 已执行命令数 / 失败数 |
| `rpt` / `fail` / `maxMs` | HID 报告发送数 / 失败数 / 单次最长等待 ms |
| `mtu` / `peers` / `cli` | 首选 MTU / 连接数 / CLI 会话是否已认证 |
| `pair` | 剩余配对窗口秒数，0 = 已关闭 |

明文通道通过 `status` 特征 notify；加密 CLI 会话额外通过 `B` 流的 `'s'` 消息推送同一份 JSON。

## 4. 最小客户端示例

```python
# scripts/ble-probe.py 的完整版
from bleak import BleakClient
CMD = "6e400001-a9e8-4b1b-9c39-6d6f8a3c0001"
REPLY = "6e400001-a9e8-4b1b-9c39-6d6f8a3c0002"

async with BleakClient(address) as c:
    def on_reply(_, data): print("reply:", data.decode())
    await c.start_notify(REPLY, on_reply)
    await c.write_gatt_char(CMD, b"1 ping")
    await c.write_gatt_char(CMD, b"2 home")
    await c.write_gatt_char(CMD, b"3 move 120 80")
    await c.write_gatt_char(CMD, b"4 click")
```

电脑侧已统一为单一 Python 运行时 `host/`：把 `DaemonRequest → DaemonResponse`
契约直接实现在 `host/daemon.py`（P1），底层 transport 是 `...0010` 加密 CLI
通道，由 `host/cli_client.py` 提供（P0-7 已字节级验证）。不再有 TypeScript
MCP server / Go daemon 两层；历史契约见 [daemon-protocol.md](daemon-protocol.md)。

**加密 CLI 客户端（P0-7 已验证）**：`host/cli_client.py` 是上游 `esp32agent`
proto 的 Python 复刻（本机无需 Go 工具链）；`scripts/p0-7-cli.py` 用它完成
PAIR → HELLO → DATA → 断连重连的真机验证。先跑
`python -m host.cli_client --vectors docs/upstream-cli-vectors.json`
（20 项黄金向量断言，证明与上游 Go CLI 字节级一致），再连板子。
P0-7 实测 12/12 PASS，结果见 `docs/p0-7-cli.json`。
