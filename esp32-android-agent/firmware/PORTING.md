# 裁剪 ESP32-S3 固件（上游 hardware/hid_bridge/ → Android 版）

这份目录是上游固件的**未改造基线**（95 个文件）。Android 版不需要 AirPlay 接收，因此可以砍掉整个视频链路，固件只剩「HOGP 蓝牙鼠标键盘 + 加密 CLI 命令服务」两件事。

## 0. 先编译通过，再按清单删

用上游 `firmware/flash.sh --ble-hid --build-only` 先确认基线能编译（需要 arduino-cli、ESP32 core 3.3.x、NimBLE-Arduino 2.5.x，且 `flash.sh` 会应用 `nimble_cfg.h` 里的 BLE 缓冲区配置，务必走脚本而不是直接 Arduino IDE）。

## 1. 保留（核心）

| 文件 | 作用 |
|---|---|
| `hid_bridge.ino` | 主 setup/loop，需裁剪（见第 3 节） |
| `ble_hid.cpp/.h`、`ble_hid_target.h` | NimBLE HOGP 设备：鼠标 + 键盘 + Consumer Control report、配对会话、断连自动 `release` 所有按键 |
| `hid_keys.h` | HID 键码表 |
| `ble_link.cpp/.h` | BLE GATT 服务与广播 |
| `cli_link.cpp/.h`、`cli_tcp.cpp/.h` | CLI 服务 `...0010` 的帧收发（X25519 / HKDF / AES-GCM，见 `docs/upstream/cli-protocol.md`） |
| `logbuf.*`、`board_support.*`、`diag.*`、`nimble_cfg.h`、`version.h` | 支撑代码 |
| `ota.*`（可选） | 若保留 OTA 升级 |

`ble_hid.cpp` 的 report map 目前是：

```cpp
TUD_HID_REPORT_DESC_MOUSE(HID_REPORT_ID(1)),
TUD_HID_REPORT_DESC_KEYBOARD(HID_REPORT_ID(2)),
TUD_HID_REPORT_DESC_CONSUMER(HID_REPORT_ID(3))
```

**保持相对鼠标，不要改成绝对鼠标**。Android 会把 Generic Desktop 下的绝对 X/Y 当相对位移处理（社区实测），`abs_mouse.h` 那套 0–32767 的描述符只对 iOS USB 有效。若将来要做绝对触控，需另写 Digitizer `0x0D / Touch Screen 0x04` 描述符并逐机型验证，不能作为默认路径。

## 2. 删除（AirPlay 与 iOS 专属）

```
video_link.cpp/.h
wifi_video.cpp/.h
wifi_video_tcp.cpp/.h
src/airplay/**            # UxPlay 移植的 AirPlay receiver
voice_rec.cpp/.h          # StopWatch 板载麦克风
stopwatch_*.cpp/.h
stopwatch_pages.cpp
note4_battery.h
abs_mouse.h               # USB 绝对鼠标，Android 无效
netcfg.cpp/.h             # 若不需要板子加入家庭 Wi-Fi
```

删完后 `hid_bridge.ino` 里对应的 `#include`、AirPlay 初始化、UDP/IDR/GOP 管理、`snap`/`stream`/`res`/`fps` 命令、`onVideo` 回调一并移除。

## 3. 命令集精简

保留（`docs/upstream/ble-protocol.md` 有完整语义）：

```
ping / home / move DX DY / press / release / click / scroll A B
type TEXT / key COMBO / reset / result ID / unpair
flick DX DY [SPEED] / press_for MS
```

删除（全部与 AirPlay 视频相关）：`stream on|off`、`snap`、`res W H`、`fps N`、`bench KB`、`coex`、`own IP`。

`status` JSON 精简为：

```json
{"up":123456,"rst":"power-on","heap":81234,"usb":"ok|asleep|off",
 "ble":{"mtu":247,"n":1},"hid":"paired|unpaired|connected"}
```

去掉 `ap/w/h/kbps/fps/idr/gop/udp/lost/own/net/ip/sta` 等字段。

## 4. 广播身份简化

上游用两套轮换广播地址：`...0000` 给 iOS App、`...0010` 给电脑 CLI，因为两边要同时连。Android 版**没有配套手机 App**，只有电脑 CLI：

- 只保留 `...0010` 一套广播即可，省掉约 9 KB 内部 RAM 的 extended advertising 需求。
- HID 输入链路与 CLI 命令链路是**两条独立的 BLE 连接**：HID 走 Android 系统蓝牙配对（Settings → Bluetooth），CLI 走应用层 X25519 加密（不经 OS 配对，避开 stale bond）。`status` 要分别报 `hid` 与 `ble`。
- 任意一条链路断开 → 立即释放所有鼠标按键/修饰键，并把指针状态复位；重连后 daemon 侧重新 `home` 归零。

## 5. Android 侧的配对与供电

- 上电后 3 分钟配对窗口保留（防陌生人占用连接槽）。
- Android 12+ 的 BLUETOOTH_SCAN / CONNECT 权限是**手机 App 侧**才需要的；本项目手机端不装 App，用户在系统蓝牙设置里手动配对即可，无权限问题。
- Android 原生显示鼠标指针，**不需要 AssistiveTouch**（这是相对 iOS 最大的简化）。
- BLE HID 模式下没有 USB 数据线给板子供电，板子需独立 USB 电源（充电器/充电宝）。
- USB 调试只用于 adb 取帧，与板子无关；两者可以同时工作。

## 6. 验证顺序

1. 刷机 → Android 蓝牙设置里出现并配对成功。
2. `adb shell getevent -i` 确认设备被识别为鼠标（`REL_X/REL_Y` + `BTN_LEFT`），而不是绝对触控。
3. 发 `move 100 0` 测像素位移，重复不同速度，测出鼠标加速曲线 → 写入 `pixelsPerHidUnit`。
4. 归零：`move -127 -127` × 40，确认指针稳定停在左上角。
5. `click` / `press`+`move`+`release` / `scroll` / `type` / `key` / Consumer Control（HOME、BACK、RECENTS）逐项验证。

详见 `docs/p0-hardware-checklist.md`。
