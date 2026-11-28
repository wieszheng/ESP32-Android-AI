# ESP32-WROOM-32E 接线与烧录

## 1. 你手上可能是两种形态

### A. DevKit v1 / 开发板（推荐，最省事）

板上已有 USB-UART（CH340C / CP2102）、3.3 V LDO、BOOT 与 EN 按键、自动下载电路。
**直接插 USB 线即可**，PlatformIO 会自动复位进下载模式。

```
pio run -t upload
pio device monitor
```

Windows 下若识别不到串口，装 CH340 / CP210x 驱动；`pio device list` 可查端口。
若自动下载失败，手动：按住 **BOOT** → 短按 **EN** → 松开 BOOT，然后执行 upload。

### B. 裸 WROOM-32E 模组

需要自己搭最小系统。**最容易踩的坑是供电**：BLE 发射瞬间峰值可达
~500 mA，CH340 的 3.3 V 输出通常只有 100–150 mA，会导致上电后反复 brownout 重启。

| 模组引脚 | 接到 | 说明 |
|---|---|---|
| `3V3` | 外部 3.3 V LDO 输出 | **≥ 500 mA**，AMS1117-3.3 勉强，建议 AP2112K / HT7333 / LD1117 加 100 µF + 0.1 µF 退耦 |
| `GND` | 共地 | USB-UART、LDO、模组三者共地 |
| `EN` | 10 kΩ 上拉到 3V3 + 按键到 GND | 低电平复位 |
| `GPIO0` (BOOT) | 10 kΩ 上拉到 3V3 + 按键到 GND | 拉低 + 复位 = 下载模式 |
| `GPIO1` (TXD0) | USB-UART 的 **RX** | 交叉 |
| `GPIO3` (RXD0) | USB-UART 的 **TX** | 交叉 |
| `GPIO2` | 悬空（或只接上拉） | 下载时不能拉低 |
| `GPIO15` | 悬空 / 上拉 | 下载时不能拉高 |
| `GPIO5/16/17/18/19/21/22/23` | 不用 | 本项目不占任何 GPIO |

裸模组没有自动下载电路，烧录时序固定为：

1. 按住 BOOT（GPIO0 = 0）
2. 短按 EN（复位）
3. 松开 BOOT
4. 立即执行 `pio run -t upload`

> **天线净空**：WROOM-32E 是 PCB 板载天线，模组天线端（丝印 "ANT" 一侧）
> 必须伸出板边或按 datasheet 保留 ≥ 15 mm 净空区，下方所有层不得铺铜。
> 把天线压在金属外壳或地平面上会让 BLE 距离掉到 10 cm 以内。

## 2. platformio.ini 变体

默认 `board = esp32dev`（4 MB flash，无 PSRAM），对应最常见的
ESP32-WROOM-32E(4MB)。若你的模组是 8 MB / 16 MB：

```ini
board_upload.flash_size = 8MB
board_build.partitions  = default_8MB.csv
```

16 MB 用 `default_16MB.csv`。**不要**开 `board_build.psram = enabled`——
WROOM-32E 没有 PSRAM，开了会在启动时挂死（WROVER 才有）。

若要把 BLE 发射功率拉满（板子离手机较远时），在 `build_flags` 加：

```ini
    -D CONFIG_BT_NIMBLE_TX_POWER=9
```

或运行时在 `setup()` 调 `esp_ble_tx_power_set(ESP_BLE_PWR_TYPE_DEFAULT, ESP_PWR_LVL_P9)`。

## 3. 编译与烧录

```bash
cd firmware
pio run                       # 编译，产出 .pio/build/esp32-wroom32e/firmware.bin
pio run -t upload             # 烧录
pio run -t upload && pio device monitor
pio run -t erase              # 全片擦除（换 SDK 版本或 bond 混乱时用）
pio run -t clean              # 清编译缓存
```

首次 `pio run` 会下载 espressif32 platform、xtensa 工具链与 NimBLE-Arduino（8.0.0 还需 `framework-arduinoespressif32-esp32-libs`；Windows 需启用长路径 `LongPathsEnabled=1` 才能解压其中的 esp-matter 头文件）
（约 200–400 MB），耗时取决于网络。

### 验证烧录成功

```
=== esp32-wroom32e fw 0.1.0 ===
heap at boot: 234568 bytes, no PSRAM (classic ESP32)
hid: HOGP ready, report map 167 bytes
cli: 0 paired client(s), board id A0B1C2D3E4F5, window 180 s
ble: advertising as 'ESP32 Agent E4F5'
ready as 'ESP32 Agent E4F5', heap=198764
```

注意 `heap`：编译后空闲堆应 > 150 KB。若低于 80 KB，说明
`CONFIG_BT_NIMBLE_MAX_CONNECTIONS` 或 MSYS 缓冲开太大，回调小即可。

## 4. 常见故障

| 现象 | 原因 | 处理 |
|---|---|---|
| 反复 `rst":"brownout"` | 供电不足 / 线太长 | 换 ≥500 mA LDO，加 100 µF 电解，缩短 USB 线 |
| `Failed to connect to ESP32: Timed out` | 没进下载模式 | 手动 BOOT+EN 时序；确认 TX/RX 交叉；`upload_speed` 降到 115200 |
| 串口乱码 | 晶振/波特率 | 固定 115200 8N1；`monitor_speed` 与 `Serial.begin` 一致 |
| `Guru Meditation` / 反复重启 | PSRAM 误开 / 分区表不匹配 | 关闭 PSRAM；擦除后重烧 |
| 编译报 `MBEDTLS_PRIVATE` / `mbedtls_hkdf` 未定义 | mbedTLS 版本差异 | 已在 `src/portable/cli_proto.c` 打了兼容 shim，见文件头注释 |
| NimBLE 与 Bluedroid 符号冲突 | 同时 include 了两套 BLE 库 | 本项目只用 `NimBLEDevice.h`，不要 include `BLEDevice.h` |
| 手机搜不到设备 | 天线被遮挡 / 广播未启动 | 看串口 `ble: advertising as …`；检查天线净空区 |
| Android 配对后立刻断开 | HOGP 安全等级不匹配 | 确认 `setSecurityAuth(true, false, true)`；Android 侧忘记设备后重配 |

## 5. 与电脑侧的连接顺序

```
[板子上电] ── 3 分钟配对窗口 ──> [esp32agent pair]  (BLE，应用层加密，不走 OS 配对)
                                        │
[Android 设置 → 蓝牙 → 配对 "ESP32 Agent XXXX"]     (HOGP，系统级 bond)
                                        │
[scrcpy 取帧] + [Agent 发 "<id> <command>"] ──> 完成闭环
```

两条链路互不依赖，但**都必须在 Android 已开机且蓝牙打开**的前提下。
CLI 配对窗口只在开机 3 分钟内开着，错过就重新上电（`unpair` 不会重开窗口）。
