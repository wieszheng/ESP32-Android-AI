#!/usr/bin/env python3
"""C group (2/2): one-shot, READ-ONLY health diagnosis of the whole rig.

Checks Python / dependencies / pair keys / external binaries, plus (when the
phone is attached) adb device state, HID Mouse+Keyboard, HOGP bond, wakefulness
and logical resolution. Optional deeper probes are opt-in:

  --serial PORT  open the CP210x debug port (DTR/RTS LOW *before* open(), the
                 iron rule) and send only `info` / `status`. Windows: COM7;
                 macOS: /dev/cu.usbserial-*; Linux: /dev/ttyUSB*
  --ble          BLE scan for `ESP32 Agent ...` advertising

HARD RULE: this script NEVER issues `adb shell input ...`. Every action on the
phone goes out as a BLE HID report from the ESP32. All adb calls here are
read-only dumps. Serial probing is opt-in because opening the port can disturb
a live BLE link on some hosts.

    python scripts/doctor.py
    python scripts/doctor.py --serial COM7 --ble
    python scripts/doctor.py --serial /dev/cu.usbserial-0001 --ble
    python scripts/doctor.py --offline --json    # CI self-test, never fails
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from host import config as C  # noqa: E402

CHECKS: list[dict] = []


def add(name: str, status: str, detail: str = "", hint: str = "") -> None:
    """status: ok | warn | fail | skipped."""
    CHECKS.append({"name": name, "status": status,
                   "detail": str(detail)[:300], "hint": hint})


def serial_examples(system: str = "") -> str:
    """D-1: CP210x port names differ per host OS (injectable for guards)."""
    system = system or platform.system()
    if system == "Darwin":
        return "/dev/cu.usbserial-*"
    if system == "Linux":
        return "/dev/ttyUSB*"
    return "COM7"


def ble_hint(system: str = "") -> str:
    """D-1: the Windows 'forget device' remedy does not apply elsewhere."""
    system = system or platform.system()
    if system == "Windows":
        return "Windows 需开启蓝牙；若被系统当鼠标接管，先在蓝牙设置「忘记此设备」。"
    if system == "Darwin":
        return ("macOS 需在「系统设置 → 隐私与安全性 → 蓝牙」给终端授权并从 "
                "Terminal.app 启动；若被接管为鼠标，在「系统设置 → 蓝牙」"
                "选「忽略此设备」。")
    return ("Linux 需确认 BlueZ / D-Bus 权限；若被接管为鼠标，用 "
            "`bluetoothctl remove <addr>` 移除配对。")


def adb_exe() -> str | None:
    if Path(C.ADB).is_file():
        return str(C.ADB)
    return shutil.which("adb")


def adb(*args: str, timeout: float = 12.0) -> str:
    exe = adb_exe()
    if not exe:
        return ""
    try:
        r = subprocess.run([exe, *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _load_setup_tools():
    p = ROOT / "scripts" / "setup-tools.py"
    spec = importlib.util.spec_from_file_location("androidagent_setup_tools", p)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader
    # @dataclass resolves annotation strings through sys.modules[cls.__module__];
    # without this registration the dynamic import raises AttributeError.
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# --- local checks (always available, no device) ------------------------------

def check_python() -> None:
    v = sys.version_info
    ok = (v.major, v.minor) >= (3, 10)
    add("python", "ok" if ok else "fail", f"{v.major}.{v.minor}.{v.micro}",
        "" if ok else "需要 Python >= 3.10（pyproject.toml / CI 覆盖 3.10 与 3.12）。")


def check_imports() -> None:
    names = ("bleak", "cryptography", "serial", "PIL")
    missing = []
    for n in names:
        try:
            __import__(n)
        except ImportError:
            missing.append(n)
    add("python-deps", "ok" if not missing else "fail",
        ", ".join(names), "运行 `python -m pip install -e .`。"
        if missing else "")


def check_keys() -> None:
    spec = ((C.CLIENT_ID_FILE, 16, "client_id"), (C.PAIR_KEY_FILE, 32, "pair_key"))
    out = []
    for p, size, label in spec:
        if not p.is_file():
            out.append(f"{label}: 缺失")
        elif p.stat().st_size != size:
            out.append(f"{label}: 大小 {p.stat().st_size} B != {size} B")
        else:
            out.append(f"{label}: {size} B OK")
    bad = any("缺失" in o or "!=" in o for o in out)
    add("pair-keys", "warn" if bad else "ok", f"{C.AGENT_HOME} | " + " / ".join(out),
        "首次运行会在 180 s PAIR 窗口内自动配对并生成；不要手工复制或提交密钥。"
        if bad else "")


def check_external_tools(offline: bool) -> None:
    try:
        st = _load_setup_tools()
        checks = st.check_all()
    except Exception as e:
        add("external-tools", "warn" if offline else "fail",
            f"{type(e).__name__}: {e}", "检查 scripts/setup-tools.py 是否可导入。")
        return
    for c in checks:
        status = {"ok": "ok", "missing": "missing", "invalid": "invalid",
                  "skipped": "skipped"}.get(c.status, "warn")
        # CI has no downloaded binaries by design: never turn that into a
        # failure of the diagnosis itself.
        if offline and status in ("missing", "invalid"):
            status = "warn"
        elif status in ("missing", "invalid"):
            status = "fail"
        add(f"tool:{c.name}", status, c.detail, c.hint)


# --- device checks (read-only adb) ------------------------------------------

def check_device() -> None:
    exe = adb_exe()
    if not exe:
        add("adb", "fail", "adb not found", "运行 scripts/setup-tools.py --download。")
        return
    out = adb("devices")
    online = [l.split("\t")[0] for l in out.splitlines()
              if l.endswith("\tdevice") and not l.startswith("List")]
    add("adb-device", "ok" if online else "fail",
        ", ".join(online) if online else out.strip()[:160],
        "确认 USB 调试已授权 / 无线 adb 未 offline（adb reconnect offline）。"
        if not online else "")
    if not online:
        for n in ("device-info", "resolution", "wakefulness", "hid", "hogp-bond"):
            add(n, "skipped", "no online adb device")
        return

    model = adb("shell", "getprop", "ro.product.model").strip().splitlines()
    size = adb("shell", "wm", "size")
    m = re.search(r"Override size:\s*(\d+)x(\d+)", size) or \
        re.search(r"Physical size:\s*(\d+)x(\d+)", size)
    add("device-info", "ok",
        f"model={model[0].strip() if model else '?'} | {size.strip()[:120]}")
    if m:
        wh = (int(m.group(1)), int(m.group(2)))
        ok = wh == (C.SCREEN_W, C.SCREEN_H)
        add("resolution", "ok" if ok else "warn", f"{wh[0]}x{wh[1]}",
            "与 host/config.py 的 SCREEN_W/H 不符：HID 点击会整体偏斜，"
            "须重新标定（scripts/calibrate-focus.py）。" if not ok else "")
    else:
        add("resolution", "warn", "wm size 未解析", "确认 adb shell wm size 可读。")

    power = adb("shell", "dumpsys", "power")
    wake = re.search(r"mWakefulness=(\w+)", power)
    add("wakefulness", "ok", wake.group(1) if wake else "unknown",
        "若 Dozing/Asleep，调用 `wake` 工具（BLE HID 净零双报告），"
        "不要用 adb keyevent 26。" if wake and wake.group(1) != "Awake" else "")

    inp = adb("shell", "dumpsys", "input")
    has_mouse = "ESP32 Agent" in inp and "Mouse" in inp
    has_kbd = "ESP32 Agent" in inp and "Keyboard" in inp
    add("hid", "ok" if (has_mouse and has_kbd) else "fail",
        f"Mouse={has_mouse} Keyboard={has_kbd}",
        "Android 未认到板子：确认 HOGP bond 未清（unpair 会删，unpair-cli 不会）、"
        "板子已重新广播、蓝牙设置里未「忘记此设备」。"
        if not (has_mouse and has_kbd) else "")

    bt = adb("shell", "dumpsys", "bluetooth_manager")
    bonded = "ESP32 Agent" in bt
    add("hogp-bond", "ok" if bonded else "warn",
        "ESP32 Agent in bond list" if bonded else "not found",
        "手机侧看不到板子配对记录时，需要手动重连 ESP32 Agent 948C。"
        if not bonded else "")


def check_serial(port: str) -> None:
    """CP210x debug port. DTR/RTS MUST be low BEFORE open() or the board resets."""
    try:
        import serial
    except ImportError:
        add("serial", "fail", "pyserial missing", "python -m pip install pyserial")
        return
    s = serial.Serial()
    s.port, s.baudrate, s.timeout = port, 115200, 0.05
    s.dtr = False      # iron rule: CP210x auto-download circuit
    s.rts = False
    try:
        s.open()
        s.write(b"1 info\n")
        buf = ""
        import time
        t0 = time.monotonic()
        while time.monotonic() - t0 < 1.5:
            chunk = s.read(4096)
            if chunk:
                buf += chunk.decode("utf-8", "replace")
            if re.search(r"^1 ok\b", buf, re.M):
                break
            time.sleep(0.03)
        ok = bool(re.search(r"^1 ok\b", buf, re.M))
        add("serial", "ok" if ok else "fail",
            (buf.strip().splitlines() or ["no reply"])[-1][:160],
            "检查串口名 / 波特率 115200 / 板子供电；确认 platformio.ini "
            "的 monitor_dtr=0 / monitor_rts=0 未被改回。" if not ok else "")
        peers = re.search(r"peers:\s*(\d+)", buf)
        add("dual-central", "ok" if (peers and int(peers.group(1)) >= 2) else "warn",
            f"peers={peers.group(1) if peers else 'not in info reply'}",
            "双 central 需要 Android HOGP 与电脑 CLI 同时在线；"
            "固件 ble_poll() 每秒自愈重广播。" if not peers else "")
    except Exception as e:
        add("serial", "fail", f"{type(e).__name__}: {e}",
            "串口被占用（串口监视器 / IDE）或端口名不对。")
    finally:
        try:
            s.close()
        except Exception:
            pass


def check_ble() -> None:
    try:
        from bleak import BleakScanner
    except ImportError:
        add("ble-advertising", "fail", "bleak missing", "python -m pip install bleak")
        return
    try:
        found = asyncio.run(BleakScanner.discover(timeout=8.0, return_adv=True))
    except TypeError:                       # older bleak has no return_adv
        found = asyncio.run(BleakScanner.discover(timeout=8.0))
    except Exception as e:
        add("ble-advertising", "warn", f"{type(e).__name__}: {e}", ble_hint())
        return
    pairs = found.items() if isinstance(found, dict) else ((d, None) for d in found)
    hits = []
    for dev, adv in pairs:
        name = getattr(dev, "name", "") or ""
        if "ESP32 Agent" in name:
            uuids = [str(u).lower() for u in
                     (getattr(adv, "service_uuids", None) or [])]
            hits.append({"address": getattr(dev, "address", ""),
                         "name": name, "uuids": uuids[:8]})
    hint = ""
    if not hits:
        hint = ("扫描不到板子：确认已供电、未被系统 HOGP 接管为鼠标，"
                "必要时在手机蓝牙设置重新连接。" + " " + ble_hint())
    add("ble-advertising", "ok" if hits else "warn",
        json.dumps(hits, ensure_ascii=False)[:260], hint)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--serial", default="",
                    help=f"CP210x port, e.g. {serial_examples()} (opt-in)")
    ap.add_argument("--ble", action="store_true", help="scan BLE advertising (opt-in)")
    ap.add_argument("--offline", action="store_true",
                    help="CI self-test: local checks only, never fails")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    check_python()
    check_imports()
    check_keys()
    check_external_tools(a.offline)
    if a.offline:
        for n in ("adb", "adb-device", "device-info", "resolution",
                  "wakefulness", "hid", "hogp-bond", "serial",
                  "dual-central", "ble-advertising"):
            add(n, "skipped", "offline mode: hardware probe disabled")
    else:
        check_device()
        if a.serial:
            check_serial(a.serial)
        else:
            add("serial", "skipped",
                f"pass --serial {serial_examples()} to probe the debug port")
            add("dual-central", "skipped", "needs --serial")
        if a.ble:
            check_ble()
        else:
            add("ble-advertising", "skipped", "pass --ble to scan")

    fails = [c["name"] for c in CHECKS if c["status"] == "fail"]
    payload = {"mode": "offline" if a.offline else "full",
               "checks": CHECKS, "failures": fails,
               "ok": not fails or a.offline}
    if a.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for c in CHECKS:
            print(f"[{c['status']:<8}] {c['name']:<18} {c['detail']}")
            if c["hint"] and c["status"] not in ("ok", "skipped"):
                print(f"           建议：{c['hint']}")
        print(f"\n诊断完成：{len(CHECKS)} 项，fail {len(fails)} 项"
              + ("（offline 自检恒返回 0）" if a.offline else ""))
    return 0 if (a.offline or not fails) else 1


if __name__ == "__main__":
    raise SystemExit(main())
