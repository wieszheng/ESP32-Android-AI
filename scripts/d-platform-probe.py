#!/usr/bin/env python3
"""D-1 guard: platform-neutral tool resolution + platform-aware advice.

Pure / offline: no BLE, no adb, no phone, no network. Every decision function
takes injectable inputs, so all three host OSes can be asserted on any runner
(Windows / macOS / Linux), including in CI where no binary is installed.

    python scripts/d-platform-probe.py
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from host import config as C  # noqa: E402
from host import hogp_guard as HG  # noqa: E402

PASSED = 0
FAILED = 0


def ck(label: str, cond: bool, extra: str = "") -> None:
    global PASSED, FAILED
    if cond:
        PASSED += 1
    else:
        FAILED += 1
        print(f"FAIL {label} {extra}")


def src(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def load_script(name: str, mod_name: str):
    p = ROOT / "scripts" / name
    spec = importlib.util.spec_from_file_location(mod_name, p)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    # @dataclass resolves annotation strings through sys.modules[cls.__module__].
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


ST = load_script("setup-tools.py", "androidagent_setup_tools_probe")
DOC = load_script("doctor.py", "androidagent_doctor_probe")

# --- A. adb resolution (the real macOS hard blocker) ------------------------
local = ROOT / "tools" / "platform-tools" / C._adb_name()
ck("override wins over local + PATH",
   C._choose_adb("/opt/custom-adb", local, True, "/usr/bin/adb")
   == Path("/opt/custom-adb"))
ck("project-local binary wins over PATH",
   C._choose_adb(None, local, True, "/usr/bin/adb") == local)
ck("PATH is used when the local binary is missing",
   C._choose_adb(None, local, False, "/usr/bin/adb") == Path("/usr/bin/adb"))
ck("falls back to the diagnostic local path",
   C._choose_adb(None, local, False, None) == local)
ck("adb binary name matches the host OS",
   C._adb_name() == ("adb.exe" if os.name == "nt" else "adb"))
ck("resolve_adb returns a Path", isinstance(C.resolve_adb(), Path))
ck("module-level ADB is a Path", isinstance(C.ADB, Path))

_old = os.environ.get("ANDROID_AGENT_ADB")
os.environ["ANDROID_AGENT_ADB"] = "/opt/env-override-adb"
try:
    ck("resolve_adb honors ANDROID_AGENT_ADB",
       C.resolve_adb() == Path("/opt/env-override-adb"))
finally:
    if _old is None:
        os.environ.pop("ANDROID_AGENT_ADB", None)
    else:
        os.environ["ANDROID_AGENT_ADB"] = _old

_cfg = src("host/config.py")
ck("config.py no longer hard-codes adb.exe as the only default",
   '"adb.exe")))' not in _cfg and "ANDROID_AGENT_ADB" in _cfg)
ck("resolve_adb falls back to shutil.which",
   'shutil.which("adb")' in _cfg)
ck("FrameSource / ScrcpySession still consume C.ADB",
   "C.ADB" in src("host/frame_source.py")
   and "C.ADB" in src("host/scrcpy.py"))

# --- B. external-binary hints ------------------------------------------------
_st_src = src("scripts/setup-tools.py")
ck("setup-tools ships a Darwin platform-tools URL",
   '"Darwin": "https://dl.google.com' in _st_src)
ck("download dest is platform-specific",
   'ffmpeg.exe" if system == "Windows"' in _st_src)
ck("Darwin ffmpeg hint suggests brew",
   "brew install ffmpeg" in ST.ffmpeg_hint("Darwin"))
ck("Linux ffmpeg hint suggests the package manager",
   "apt install ffmpeg" in ST.ffmpeg_hint("Linux"))
ck("Windows ffmpeg hint mentions ffmpeg.exe",
   "ffmpeg.exe" in ST.ffmpeg_hint("Windows"))
ck("non-Windows ffmpeg hint has no Windows-only advice",
   "gyan.dev" not in ST.ffmpeg_hint("Darwin")
   and "gyan.dev" not in ST.ffmpeg_hint("Linux"))
ck("default ffmpeg_hint is non-empty", len(ST.ffmpeg_hint()) > 10)
# ffmpeg is NO LONGER a runtime dependency (H.264 decoder removed). The
# optional helper must report "skipped", never "missing"/"invalid", so a
# strict `--check` never fails just because no decoder binary is installed.
ck("ffmpeg is optional (check_ffmpeg reports skipped)",
   ST.check_ffmpeg().status == "skipped"
   and "not required" in ST.check_ffmpeg().detail)
ck("check_all keeps the optional ffmpeg check but never requires it",
   "check_ffmpeg()" in src("scripts/setup-tools.py")
   and all(c.name != "ffmpeg" or c.status == "skipped"
           for c in ST.check_all()))
_hint = ST.adb_hint()
_win = os.name == "nt"
ck("adb_hint matches the host platform",
   ("AdbWinApi" in _hint) == _win and ("chmod" in _hint) != _win)

# --- C. HOGP advice is platform-aware, classifier stays unchanged -----------
win = HG.platform_remedy("win32")
mac = HG.platform_remedy("darwin")
lin = HG.platform_remedy("linux")
ck("win32 remedy is the historical REMEDY", win == HG.REMEDY)
ck("win32 remedy still mentions 忘记 + dongle (E9 guard intact)",
   any("忘记" in x for x in win) and any("dongle" in x for x in win))
ck("darwin remedy mentions 系统设置 + CoreBluetooth",
   "系统设置" in " ".join(mac) and "CoreBluetooth" in " ".join(mac))
ck("darwin remedy mentions Terminal.app",
   "Terminal.app" in " ".join(mac))
ck("darwin remedy has no Windows-settings path",
   "蓝牙和其他设备" not in " ".join(mac))
ck("linux remedy mentions bluetoothctl",
   "bluetoothctl" in " ".join(lin))
ck("format_advice uses platform_remedy",
   '" ".join(platform_remedy())' in src("host/hogp_guard.py"))
base = C.BASE_UUID
bad = HG.diagnose(["00001812-0000-1000-8000-00805f9b34fb"], "ble")
ck("format_advice still lists the missing service / chars",
   base + "0010" in HG.format_advice(bad)
   and base + "0012" in HG.format_advice(bad))
ck("connect error decoration preserves the exception text",
   "TimeoutError" in HG.decorate_connect_error(TimeoutError("boom")))
ck("scan error decoration still mentions local_name",
   "local_name" in HG.decorate_scan_error(RuntimeError("x")))
ck("diagnose() still returns the unchanged REMEDY (pure classifier)",
   bad["advice"] == HG.REMEDY and bad["takeover"] is True)

# --- D. doctor hints ---------------------------------------------------------
ck("Darwin serial example is /dev/cu.*",
   "/dev/cu" in DOC.serial_examples("Darwin"))
ck("Linux serial example is /dev/ttyUSB*",
   "/dev/ttyUSB" in DOC.serial_examples("Linux"))
ck("Windows serial example is COM7",
   "COM7" in DOC.serial_examples("Windows"))
ck("Darwin BLE hint mentions Terminal.app",
   "Terminal.app" in DOC.ble_hint("Darwin"))
ck("Linux BLE hint mentions bluetoothctl",
   "bluetoothctl" in DOC.ble_hint("Linux"))
ck("Windows BLE hint mentions 忘记此设备",
   "忘记此设备" in DOC.ble_hint("Windows"))
ck("doctor --serial help is platform-aware",
   "serial_examples()" in src("scripts/doctor.py"))

# --- E. D-0: platform declarations + distribution hygiene ------------------
_pp = src("pyproject.toml")
_ci = src(".github/workflows/ci.yml")
ck("pyproject declares macOS support",
   "Operating System :: MacOS :: MacOS X" in _pp)
ck("CI runs the offline suite on macOS", "macos-latest" in _ci)
ck("QUICKSTART exists for new users",
   (ROOT / "docs" / "QUICKSTART.md").is_file())
_json_blobs = "\n".join(
    p.read_text(encoding="utf-8") for p in (ROOT / "docs").glob("*.json"))
ck("evidence JSONs contain no absolute local paths",
   "C:\\\\Users" not in _json_blobs and "shwezheng" not in _json_blobs)
ck("regression report has no private LAN endpoints",
   "192.168.1.102" not in src("docs/regression-2026-11-28.md"))

print(f"{PASSED}/{PASSED + FAILED} D-0/D-1 platform assertions passed")
raise SystemExit(1 if FAILED else 0)
