#!/usr/bin/env python3
"""C group (1/2): verify / install the two REQUIRED external binaries.

`host/` is pure Python. Since the H.264/ffmpeg video stream was REMOVED
(2026-11-29), frames are captured on demand with `adb exec-out screencap -p`.
Only two binaries are needed at runtime, deliberately NOT committed:

  * adb                      tools/platform-tools/adb[.exe] (platform-specific)
  * scrcpy-server-v3.3.1     tools/scrcpy/scrcpy-server-v3.3.1
                              (CONTROL-ONLY clipboard channel for paste_text)

ffmpeg is NO LONGER a runtime dependency: `find_ffmpeg()` is a no-op shim that
always returns None. `ffmpeg_hint()` / `check_ffmpeg()` / `--ffmpeg-url` are
kept only as optional legacy helpers for anyone who still wants a decoder for
other tooling; `check_all()` deliberately does NOT require them.

Default `--check` is OFFLINE and read-only: it reports what exists, validates
`adb version`, and gives Chinese fix-up hints. `--download` is the only mode
that touches the network (platform-tools + the 90 KB scrcpy server).

    python scripts/setup-tools.py --check
    python scripts/setup-tools.py --check --json
    python scripts/setup-tools.py --download
    python scripts/setup-tools.py --offline --json   # CI self-test, never fails

No input is ever injected into the phone; this script only reads files and
runs version commands.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from dataclasses import dataclass, asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from host import config as C  # noqa: E402

PLATFORM_TOOLS_URL = {
    "Windows": "https://dl.google.com/android/repository/platform-tools-latest-windows.zip",
    "Linux": "https://dl.google.com/android/repository/platform-tools-latest-linux.zip",
    "Darwin": "https://dl.google.com/android/repository/platform-tools-latest-darwin.zip",
}
SCRCPY_SERVER_URL = (
    "https://github.com/Genymobile/scrcpy/releases/download/"
    f"v{C.SCRCPY_VERSION}/scrcpy-server-v{C.SCRCPY_VERSION}")
def ffmpeg_hint(system: str = "") -> str:
    """D-1: give an install hint that makes sense on the current host.

    ``system`` is injectable so scripts/d-platform-probe.py can assert all
    three branches offline without mocking platform.system().
    """
    system = system or platform.system()
    if system == "Darwin":
        return ("`brew install ffmpeg`（MacPorts: `sudo port install ffmpeg`）；"
                "也可把静态构建放到 tools/ffmpeg/ffmpeg，或用 "
                "ANDROID_AGENT_FFMPEG 指向已有 ffmpeg。")
    if system == "Linux":
        return ("用发行版包管理器安装 ffmpeg（如 `sudo apt install ffmpeg`）；"
                "也可把静态构建放到 tools/ffmpeg/ffmpeg，或用 "
                "ANDROID_AGENT_FFMPEG 指向已有 ffmpeg。")
    return ("下载 Windows 静态单文件构建（gyan.dev / "
            "ffmpeg-release-essentials.zip）或 `pip install imageio-ffmpeg` "
            "后把 exe 复制为 tools/ffmpeg/ffmpeg.exe；也可用 "
            "ANDROID_AGENT_FFMPEG 指向已有 ffmpeg。")


def adb_hint() -> str:
    """D-1: the DLL hint only applies to Windows."""
    if platform.system() == "Windows":
        return "adb.exe 与 AdbWinApi.dll / AdbWinUsbApi.dll 必须同目录。"
    return "确认 platform-tools 目录完整、adb 有可执行权限（chmod +x）。"


@dataclass
class Check:
    name: str
    status: str                 # ok | missing | invalid | skipped
    detail: str = ""
    hint: str = ""


def _run(exe: str, *args: str, timeout: float = 10.0) -> subprocess.CompletedProcess:
    return subprocess.run([exe, *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def _first_line(text: str) -> str:
    for ln in (text or "").splitlines():
        if ln.strip():
            return ln.strip()[:160]
    return ""


def check_adb() -> Check:
    exe = str(C.ADB)
    if not Path(exe).is_file():
        alt = shutil.which("adb")
        if alt:
            exe = alt
        else:
            return Check("adb", "missing", str(C.ADB),
                         "运行 `python scripts/setup-tools.py --download` "
                         "或把 platform-tools 解到 tools/platform-tools/。")
    try:
        r = _run(exe, "version")
        line = _first_line(r.stdout)
        if r.returncode == 0 and "debug bridge" in line.lower():
            return Check("adb", "ok", f"{exe} | {line}")
        return Check("adb", "invalid", f"rc={r.returncode} {line} {_first_line(r.stderr)}",
                     adb_hint())
    except (OSError, subprocess.SubprocessError) as e:
        return Check("adb", "invalid", f"{type(e).__name__}: {e}", adb_hint())


def check_scrcpy_server() -> Check:
    p = C.SCRCPY_SERVER_FILE
    if not p.is_file():
        return Check("scrcpy-server", "missing", str(p),
                     "运行 `python scripts/setup-tools.py --download` 取官方 "
                     f"v{C.SCRCPY_VERSION} server（约 90 KB）。")
    size = p.stat().st_size
    if size < 10000:
        return Check("scrcpy-server", "invalid", f"{p} ({size} B)",
                     "文件过小，可能是下载到 HTML 错误页；请重新下载。")
    return Check("scrcpy-server", "ok",
                 f"{p} ({size} B, expected v{C.SCRCPY_VERSION})")


def check_ffmpeg() -> Check:
    """OPTIONAL legacy helper. ffmpeg is NOT required by the runtime any more.

    `find_ffmpeg()` is a compatibility shim that always returns None, so this
    reports "not-required" instead of "missing" and never fails `--check`.
    """
    try:
        from host.scrcpy import find_ffmpeg
        exe = find_ffmpeg()
    except Exception as e:                       # pragma: no cover - import guard
        return Check("ffmpeg", "invalid", f"find_ffmpeg: {type(e).__name__}: {e}",
                     ffmpeg_hint())
    if not exe:
        return Check("ffmpeg", "skipped",
                     "not required: frames are on-demand screencap (no ffmpeg)",
                     "")
    try:
        line = _first_line(_run(str(exe), "-version").stdout)
        if "ffmpeg version" not in line.lower():
            return Check("ffmpeg", "invalid", f"{exe} | {line}", ffmpeg_hint())
        return Check("ffmpeg", "ok", f"{exe} | {line}")
    except (OSError, subprocess.SubprocessError) as e:
        return Check("ffmpeg", "invalid", f"{type(e).__name__}: {e}", ffmpeg_hint())


def check_all() -> list[Check]:
    return [check_adb(), check_scrcpy_server(), check_ffmpeg()]


def _fetch(url: str, dest: Path, timeout: float = 60.0) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="setup-tools-", dir=str(dest.parent))
    os.close(fd)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "androidagent-setup/1"})
        with urllib.request.urlopen(req, timeout=timeout) as resp, \
                open(tmp, "wb") as f:
            shutil.copyfileobj(resp, f)
        os.replace(tmp, dest)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def download(ffmpeg_url: str = "") -> list[Check]:
    out: list[Check] = []
    system = platform.system()
    url = PLATFORM_TOOLS_URL.get(system)
    if not url:
        out.append(Check("platform-tools", "invalid", f"unsupported OS {system}",
                         "请手动下载 platform-tools 并解压到 tools/。"))
    elif not Path(C.ADB).is_file():
        try:
            zpath = ROOT / "tools" / "platform-tools.zip"
            _fetch(url, zpath, timeout=180.0)
            with zipfile.ZipFile(zpath) as z:
                names = [n for n in z.namelist() if n.startswith("platform-tools/")]
                if not names:
                    raise ValueError("zip has no platform-tools/ directory")
                z.extractall(ROOT / "tools", members=names)
            zpath.unlink(missing_ok=True)
            out.append(Check("platform-tools", "ok", f"downloaded from {url}"))
        except Exception as e:
            out.append(Check("platform-tools", "invalid", f"{type(e).__name__}: {e}",
                             f"手动下载 {url} 解压到 tools/。"))
    else:
        out.append(Check("platform-tools", "ok", "already present, skipped"))

    if not C.SCRCPY_SERVER_FILE.is_file():
        try:
            _fetch(SCRCPY_SERVER_URL, C.SCRCPY_SERVER_FILE, timeout=60.0)
            out.append(Check("scrcpy-server", "ok", f"downloaded v{C.SCRCPY_VERSION}"))
        except Exception as e:
            out.append(Check("scrcpy-server", "invalid", f"{type(e).__name__}: {e}",
                             f"手动下载 {SCRCPY_SERVER_URL} 存为 "
                             f"tools/scrcpy/{C.SCRCPY_SERVER_FILE.name}。"))
    else:
        out.append(Check("scrcpy-server", "ok", "already present, skipped"))

    if ffmpeg_url:
        try:
            dest = ROOT / "tools" / "ffmpeg" / ("ffmpeg.exe" if system == "Windows"
                                                else "ffmpeg")
            _fetch(ffmpeg_url, dest, timeout=300.0)
            out.append(Check("ffmpeg", "ok", f"downloaded to {dest}"))
        except Exception as e:
            out.append(Check("ffmpeg", "invalid", f"{type(e).__name__}: {e}", ffmpeg_hint()))
    else:
        out.append(Check("ffmpeg", "skipped", "no --ffmpeg-url given", ffmpeg_hint()))
    return out


def _print(checks: list[Check], mode: str) -> None:
    for c in checks:
        print(f"[{c.status:<8}] {c.name:<16} {c.detail}")
        if c.hint and c.status not in ("ok",):
            print(f"           建议：{c.hint}")
    ok = sum(c.status == "ok" for c in checks)
    print(f"\n模式 {mode}: {ok}/{len(checks)} 项 ok；"
          f"非 ok {len(checks) - ok} 项（missing / invalid / skipped）。")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="offline read-only check (default)")
    ap.add_argument("--download", action="store_true", help="fetch platform-tools + scrcpy server")
    ap.add_argument("--ffmpeg-url", default="", help="explicit URL for a static ffmpeg binary")
    ap.add_argument("--offline", action="store_true",
                    help="CI self-test: same checks, missing binaries never fail")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    if a.download:
        mode, checks = "download", download(a.ffmpeg_url)
        strict = False
    else:
        mode, checks = "offline-selftest" if a.offline else "check", check_all()
        strict = not a.offline
    payload = {"mode": mode, "strict": strict,
               "checks": [asdict(c) for c in checks],
               "ok": all(c.status in ("ok", "skipped") or not strict
                         for c in checks)}
    if a.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _print(checks, mode)
    return 0 if (not strict or payload["ok"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
