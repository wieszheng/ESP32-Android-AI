#!/usr/bin/env python3
"""LEGACY real-device smoke for the OLD scrcpy H.264/ffmpeg video stream.

.. warning:: DO NOT RUN against the current runtime.

The permanent video stream was REMOVED on 2026-11-29. `host/scrcpy.py` is now
a CONTROL-ONLY clipboard channel (video=false audio=false control=true):
`latest_frame()` returns None, `status()["frames"]` is 0, and `find_ffmpeg()`
returns None. Frames come from on-demand `adb exec-out screencap -p` via
`host/screen_source.py`. The assertions below (ffmpeg resolves, decoded frames,
memory-read capture) describe the retired pipeline and will fail by design.

Kept as a historical protocol record. For the current on-demand contract use
`scripts/mcp-client-smoke.py --live-loop` and `scripts/e6-tools-smoke.py`.

Original description follows.

Brings up host.scrcpy.ScrcpySession directly (no BLE, no daemon), so it can be
run independently of firmware work. Verifies:

  * ffmpeg resolves and the scrcpy server starts with raw_stream=true
  * decoded frames arrive at full physical resolution (1080x2376)
  * FrameSource.capture() is a memory read, not a screencap round trip
  * SET_CLIPBOARD writes real Chinese to the phone clipboard
  * teardown removes the adb forward and kills the device-side server

Bench note: ANDROID_AGENT_SCRCPY_POWER_ON defaults to 1 here so a dozing
screen is lit. scrcpy's powerOn uses the system PowerManager API -- it does
NOT inject an input event; all real actions remain BLE HID.

    python scripts/scrcpy-smoke.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Import-time configuration: config.py reads these on first import.
os.environ["ANDROID_AGENT_HOME"] = tempfile.mkdtemp(prefix="androidagent-scrcpy-smoke-")
os.environ.setdefault("ANDROID_AGENT_SCRCPY_POWER_ON", "1")

from host import config as C          # noqa: E402
from host import scrcpy as SC         # noqa: E402
from host.frame_source import FrameSource  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []
LOG = ROOT / "tools" / "scrcpy" / "smoke-server.log"


def ck(name: str, cond, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))
    print(("  PASS  " if cond else "  FAIL  ") + name +
          (f"  [{detail}]" if detail and not cond else ""), flush=True)


def adb(*args: str) -> str:
    try:
        r = subprocess.run([str(C.ADB), *args], capture_output=True,
                           text=True, timeout=20, errors="replace")
        return (r.stdout + r.stderr).strip()
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def main() -> int:
    ff = SC.find_ffmpeg()
    print(f"ffmpeg      : {ff}")
    print(f"adb         : {C.ADB}")
    print(f"server jar  : {C.SCRCPY_SERVER_FILE} "
          f"({'present' if C.SCRCPY_SERVER_FILE.is_file() else 'MISSING'})")
    print(f"power_on    : {C.SCRCPY_POWER_ON} (bench only)")
    print(f"device      : {adb('shell', 'getprop', 'ro.product.model')}")
    ck("ffmpeg binary resolves", ff is not None and Path(ff).is_file(), str(ff))
    ck("scrcpy-server jar present", C.SCRCPY_SERVER_FILE.is_file())
    ck("adb binary present", Path(C.ADB).is_file(), str(C.ADB))
    if ff is None or not C.SCRCPY_SERVER_FILE.is_file():
        return finish()

    if LOG.exists():
        LOG.unlink()
    s = SC.ScrcpySession(log_path=LOG)
    s.start()

    # Wait up to 20 s for the first decoded frame.
    deadline = time.time() + 20.0
    frame = None
    while time.time() < deadline:
        frame = s.latest_frame()
        if frame is not None:
            break
        time.sleep(0.3)
    st = s.status()
    print("status      :", st, flush=True)
    ck("scrcpy link ready", st["ready"] is True, str(st.get("error")))
    ck("decoded at least one frame", st["frames"] >= 1, str(st["frames"]))
    ck("first frame delivered", frame is not None)
    if frame is None:
        s.close()
        return finish()
    png, w, h, luma = frame
    ck("frame is PNG", png.startswith(b"\x89PNG"), png[:8].hex())
    ck("frame 1080x2376 physical pixels", (w, h) == (C.SCREEN_W, C.SCREEN_H),
       f"got {w}x{h}")
    ck("frame is not black", luma > 12.0, str(luma))

    # Continuous stream: frame count must keep growing.
    before = s.status()["frames"]
    time.sleep(1.5)
    after = s.status()["frames"]
    ck("video stream is continuous", after > before, f"{before} -> {after}")
    ck("last frame age < 3 s",
       s.status()["lastFrameAgeS"] is not None
       and s.status()["lastFrameAgeS"] < 3.0,
       str(s.status()["lastFrameAgeS"]))

    # screenshot() must be a memory read, not an adb round trip.
    fs = FrameSource()
    fs.attach_scrcpy(s)
    t0 = time.perf_counter()
    f = fs.capture()
    live_ms = (time.perf_counter() - t0) * 1000
    ck("FrameSource uses scrcpy frame", f.source == "scrcpy", f.source)
    ck("live capture < 150 ms", live_ms < 150, f"{live_ms:.1f} ms")
    try:
        t0 = time.perf_counter()
        fs._screencap_frame()
        cap_ms = (time.perf_counter() - t0) * 1000
        ck("live frame faster than screencap", cap_ms > live_ms,
           f"screencap {cap_ms:.1f} ms vs live {live_ms:.1f} ms")
        print(f"latency     : live {live_ms:.1f} ms / screencap {cap_ms:.1f} ms")
    except Exception as e:
        ck("screencap fallback available", False, f"{type(e).__name__}: {e}")

    # Unicode clipboard: DATA only, paste stays 0 (BLE HID does the paste).
    text = "中文测试 hello"
    out = s.set_clipboard(text)
    ck("SET_CLIPBOARD accepted", out["clipboard"] == "set", str(out))
    ck("SET_CLIPBOARD bytes == utf8", out["bytes"] == len(text.encode("utf-8")))
    ck("SET_CLIPBOARD paste flag 0", out["paste"] == 0)
    out2 = s.set_clipboard("第二次")
    ck("SET_CLIPBOARD sequence increments",
       out2["sequence"] == out["sequence"] + 1,
       f"{out['sequence']} -> {out2['sequence']}")
    time.sleep(1.5)

    s.close()
    time.sleep(0.8)

    # Server log is flushed on exit; confirms the device actually set it.
    try:
        log = LOG.read_text(encoding="utf-8", errors="replace")
        ck("device log: clipboard set", "Device clipboard set" in log,
           log[-300:].replace("\n", " | "))
        # log_level=info hides the DEBUG "Using video encoder" line; the
        # INFO device banner plus decoded frames already prove it started.
        ck("device log: server banner", "Device:" in log,
           log[-300:].replace("\n", " | "))
    except Exception as e:
        ck("server log readable", False, f"{type(e).__name__}: {e}")

    fwd = adb("forward", "--list")
    ck("adb forward removed", f"tcp:{C.SCRCPY_PORT}" not in fwd, fwd)
    left = adb("shell", "pgrep", "-f", "com.genymobile.scrcpy.Server")
    ck("device-side server stopped", not left.strip(), left)
    return finish()


def finish() -> int:
    passed = sum(1 for _, ok, _ in CHECKS if ok)
    print(f"\n{passed}/{len(CHECKS)} scrcpy smoke checks passed")
    return 0 if passed == len(CHECKS) else 1


if __name__ == "__main__":
    sys.exit(main())
