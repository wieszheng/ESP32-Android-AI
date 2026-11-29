"""E9: detect Windows HOGP takeover and give actionable advice.

The problem
-----------
Windows pairs the board as a system Bluetooth mouse (HOGP). Once BTHPORT has
cached the device, later bleak connections can receive a *stale GATT database*
containing only the standard HID services and none of our custom
``6e400001-...`` CLI / plain service. The symptom used to be a silent
``get_gatt_services_async`` timeout or a bare
``BleakCharacteristicNotFoundError`` for ...0012 -- with no indication that
the fix is "forget the device in Windows Bluetooth settings".

`host/cli_client.ble_connect_kwargs()` forces
``BluetoothCacheMode.UNCACHED`` as a workaround (E9: treat the symptom). This
module adds the *detection*: after connecting, inspect the discovered service
/ characteristic UUIDs. If the agent service is missing while standard HID
services are present, abort immediately with a concrete, Chinese-language
remedy instead of surfacing an opaque timeout 20 s later.

Everything here is a pure function of a UUID list, so `scripts/e-probe.py`
can assert all branches offline. No BLE call, no registry access, no writes.
The classifier itself is OS-agnostic; only the human-readable remedy is
platform-aware (D-1), because macOS / Linux use CoreBluetooth / BlueZ instead
of WinRT and need different instructions.

    python scripts/e9-hogp-check.py --transport ble    # real-device diagnosis
    python scripts/e9-hogp-check.py --offline          # pure-function demo
"""
from __future__ import annotations

import sys
from typing import Iterable

from . import config as C

BASE = C.BASE_UUID

REQUIRED: dict[str, dict] = {
    "ble": {"service": BASE + "0010",
            "chars": (BASE + "0011", BASE + "0012", BASE + "0013")},
    "plain": {"service": BASE + "0000",
              "chars": (BASE + "0001", BASE + "0002", BASE + "0003")},
}

# Services Windows exposes when it claims the board as a system HID device.
_STANDARD_HID = frozenset({
    "00001812-0000-1000-8000-00805f9b34fb", "1812",   # HID
    "0000180a-0000-1000-8000-00805f9b34fb", "180a",   # Device Information
    "0000180f-0000-1000-8000-00805f9b34fb", "180f",   # Battery
    "00001800-0000-1000-8000-00805f9b34fb", "1800",   # Generic Access
    "00001801-0000-1000-8000-00805f9b34fb", "1801",   # Generic Attribute
})

_AGENT_PREFIX = "6e400001-a9e8-4b1b-9c39-6d6f8a3c"

REMEDY = [
    "Windows 已把板子接管为系统蓝牙鼠标，只返回缓存的标准 HID 服务：",
    "① 打开「设置 → 蓝牙和其他设备」，找到 ESP32 Agent 948C，点「删除/忘记此设备」；",
    "② 等板子重新广播（约几秒，串口日志可见 advertising）后再重连；",
    "③ 若必须长期与 Windows 蓝牙鼠标共存，改用独立 USB BLE dongle 给电脑侧 CLI，",
    "   让内置适配器专门留给 Android HOGP；",
    "④ 本项目已强制 BluetoothCacheMode.UNCACHED 绕过缓存（治标），"
    "「忘记设备」才是治本；UNCACHED 偶发超时可冷却几秒后重试。",
]


def platform_remedy(sys_platform: str = "") -> list[str]:
    """D-1: user-facing HOGP advice adapted to the host OS.

    `diagnose()` deliberately keeps returning the historical Windows REMEDY so
    every offline assertion and the JSON shape stay byte-identical. Only text
    that a human actually reads (`format_advice` / error decorators) switches.
    `sys_platform` is injectable for scripts/d-platform-probe.py.
    """
    p = sys_platform or sys.platform
    if p == "win32":
        return list(REMEDY)
    if p == "darwin":
        return [
            "macOS 可能把板子接管为系统蓝牙鼠标，GATT 只返回标准 HID 服务：",
            "① 「系统设置 → 蓝牙」找到 ESP32 Agent，选「忽略此设备」，等重新广播；",
            "② 「系统设置 → 隐私与安全性 → 蓝牙」给终端 / Python 授权；"
            "从 Terminal.app 启动脚本（IDE 派生进程可能缺 Info.plist 而崩溃）；",
            "③ macOS 没有 WinRT 的 UNCACHED 绕过；必要时用独立 USB BLE dongle "
            "给电脑侧 CLI，内置适配器留给 Android HOGP；",
            "④ CoreBluetooth 的地址是 UUID 而非 MAC，ANDROID_AGENT_BLE_ADDRESS "
            "请填 bleak 扫描出的 UUID（macOS 真机双 central 尚未实测）。",
        ]
    return [
        "Linux（BlueZ）可能把板子接管为系统蓝牙鼠标，只返回标准 HID 服务：",
        "① `bluetoothctl remove <addr>` 移除配对后等板子重新广播；",
        "② 确认 bleak 的 BlueZ backend 依赖齐全、当前用户有 BLE 权限；",
        "③ Linux 没有 WinRT 的 UNCACHED 绕过；必要时用独立 USB BLE dongle "
        "给电脑侧 CLI；",
        "④ 仍失败请用 scripts/e9-hogp-check.py 导出完整 GATT 列表。",
    ]


def _platform_tail() -> str:
    if sys.platform == "win32":
        return ""
    if sys.platform == "darwin":
        return ("（macOS：另需给终端蓝牙授权、从 Terminal.app 启动；"
                "详见 docs/QUICKSTART.md）")
    return "（Linux：检查 BlueZ / D-Bus 权限；详见 docs/QUICKSTART.md）"


def _norm(uuids: Iterable) -> set[str]:
    return {str(u).strip().lower() for u in uuids if u is not None}


def diagnose(uuids: Iterable, transport: str = "ble") -> dict:
    """Pure classifier for one bleak service/characteristic discovery result.

    Returns a JSON-safe dict. ``takeover`` is only claimed when there IS a
    discovery result (an empty list means discovery itself failed, which is a
    different problem and must not be mislabelled as HOGP takeover).
    """
    t = transport if transport in REQUIRED else "ble"
    req = REQUIRED[t]
    seen = _norm(uuids)
    out = {
        "transport": t,
        "seenCount": len(seen),
        "empty": not seen,
        "agentService": False,
        "standardHid": False,
        "missingService": None,
        "missing": [],
        "takeover": False,
        "incomplete": False,
        "advice": [],
    }
    if not seen:
        return out

    agent = {u for u in seen if u.startswith(_AGENT_PREFIX) or
             u.startswith("6e400001")}
    out["agentService"] = req["service"].lower() in seen
    out["standardHid"] = bool(seen & _STANDARD_HID)
    if not out["agentService"]:
        out["missingService"] = req["service"]
    missing = [u for u in req["chars"] if u.lower() not in seen]
    out["missing"] = missing
    out["incomplete"] = bool(missing) or not out["agentService"]
    # Windows HOGP takeover: only cached standard services, no agent service.
    out["takeover"] = (not out["agentService"] and
                       (out["standardHid"] or not agent))
    if out["takeover"] or out["incomplete"]:
        out["advice"] = list(REMEDY)
    return out


def should_abort(diag: dict) -> bool:
    """An empty discovery is NOT conclusive -- let the real error surface."""
    return bool(diag.get("takeover") or diag.get("incomplete")) \
        and not diag.get("empty")


def format_advice(diag: dict) -> str:
    head = ("HOGP takeover detected: agent service missing, only cached "
            "standard HID services visible. " if diag.get("takeover") else
            "Incomplete GATT discovery: ")
    if diag.get("missingService"):
        head += f"missing {diag['missingService']}; "
    if diag.get("missing"):
        head += "missing chars " + ", ".join(diag["missing"]) + "; "
    return head + " ".join(platform_remedy())


def decorate_connect_error(exc: BaseException) -> str:
    """Attach the remedy to a connect/get-services failure without hiding it."""
    return (f"{type(exc).__name__}: {exc} | 若反复超时或找不到 "
            f"...0010/0011/0012/0013：系统可能把板子接管为蓝牙鼠标"
            "（Windows 上是 BTHPORT 缓存），请在系统蓝牙设置里忘记/忽略 "
            "ESP32 Agent 948C 后等重新广播；或改用独立 USB BLE dongle"
            "（详见 scripts/e9-hogp-check.py）。" + _platform_tail())


def decorate_scan_error(exc: BaseException) -> str:
    return (f"{type(exc).__name__}: {exc} | 扫描不到板子时，若系统曾把 "
            "ESP32 Agent 配对成蓝牙鼠标，广告里的 local_name 会被缓存为 None；"
            "本项目已用 service UUID 回退匹配。仍找不到请在蓝牙设置里"
            "「忘记/忽略此设备」，等板子重新广播，或用 "
            "ANDROID_AGENT_BLE_ADDRESS 固定地址。" + _platform_tail())


def inspect_client(client, transport: str = "ble") -> dict:
    """Collect service + characteristic UUIDs from a connected bleak client."""
    uuids: list[str] = []
    try:
        for svc in client.services:
            uuids.append(str(svc.uuid))
            for ch in getattr(svc, "characteristics", ()) or ():
                uuids.append(str(ch.uuid))
    except Exception:
        pass  # fall through to diagnose([]) -> empty, never abort on this alone
    return diagnose(uuids, transport)
