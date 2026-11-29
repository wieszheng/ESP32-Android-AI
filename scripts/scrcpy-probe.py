#!/usr/bin/env python3
"""LEGACY one-off protocol probe for the OLD scrcpy H.264 video stream.

.. warning:: The shipped runtime NO LONGER starts scrcpy with raw_stream=true.

Since 2026-11-29 `host/scrcpy.py` starts the server with
`video=false audio=false control=true` and uses ONLY the control socket for
SET_CLIPBOARD (clipboard DATA). There is no video socket, no H.264 chunk and
no ffmpeg decoder. Frames are on-demand `adb exec-out screencap -p`.

This script documents the retired wire format (bare Annex-B elementary stream
on the first socket). It still verifies the SET_CLIPBOARD control message,
which is unchanged. Kept as a historical protocol probe, not a runtime check.

Starts the server with `raw_stream=true`, connects video + control sockets over
`adb forward`, dumps the first raw H.264 chunk and sends a SET_CLIPBOARD
message. Server stdout / stderr are captured to
tools/scrcpy/probe-server.log for diagnosis.

Not part of the shipped runtime: the runtime lives in host/scrcpy.py.
"""
from __future__ import annotations

import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADB = str(ROOT / "tools" / "platform-tools" / "adb.exe")
PORT = 27183
SERVER = "/data/local/tmp/scrcpy-server.jar"
LOG = ROOT / "tools" / "scrcpy" / "probe-server.log"
H264 = ROOT / "tools" / "scrcpy" / "probe.h264"


def adb(*args: str, timeout: float = 20) -> str:
    r = subprocess.run([ADB, *args], capture_output=True, text=True,
                       timeout=timeout, errors="replace")
    return (r.stdout + r.stderr).strip()


def main() -> int:
    adb("forward", "--remove", f"tcp:{PORT}")
    print("forward:", adb("forward", f"tcp:{PORT}", "localabstract:scrcpy"), flush=True)

    args = " ".join([
        "3.3.1", "log_level=verbose",
        "video=true", "audio=false", "video_codec=h264",
        "max_size=0", "video_bit_rate=16000000", "max_fps=30",
        "tunnel_forward=true", "control=true",
        "raw_stream=true",
        "clipboard_autosync=false", "power_on=true", "cleanup=false",
    ])
    # Keep the `adb shell` process alive in the foreground: on this device a
    # backgrounded (`&`) server is killed as soon as the shell session ends.
    cmd = f"CLASSPATH={SERVER} app_process / com.genymobile.scrcpy.Server {args}"
    logf = open(LOG, "wb")
    server = subprocess.Popen([ADB, "shell", cmd], stdout=logf, stderr=logf)
    print("server pid:", server.pid, flush=True)
    time.sleep(3.0)
    print("server alive:", server.poll() is None, flush=True)

    video = control = None
    try:
        video = socket.create_connection(("127.0.0.1", PORT), timeout=5)
        print("video connected", flush=True)
        control = socket.create_connection(("127.0.0.1", PORT), timeout=5)
        print("control connected", flush=True)
        video.settimeout(5.0)

        # raw_stream: no dummy byte, no device meta, no codec meta, no frame
        # meta -- the video socket is a bare Annex-B H.264 elementary stream.
        chunks = []
        total = 0
        deadline = time.time() + 8.0
        while time.time() < deadline and total < 2 * 1024 * 1024:
            try:
                b = video.recv(65536)
            except socket.timeout:
                break
            if not b:
                print("video EOF", flush=True)
                break
            chunks.append(b)
            total += len(b)
        data = b"".join(chunks)
        print("first video bytes:", total, "hex:", data[:64].hex(), flush=True)
        print("start code offsets:", data.find(b"\x00\x00\x00\x01"),
              data.find(b"\x00\x00\x01"), flush=True)
        if data:
            H264.write_bytes(data)
            print("saved", H264.name, len(data), "bytes", flush=True)

        text = "中文测试 hello".encode("utf-8")
        msg = (bytes([9]) + struct.pack(">Q", 1) + bytes([0]) +
               struct.pack(">I", len(text)) + text)
        control.sendall(msg)
        print("sent SET_CLIPBOARD:", len(msg), "bytes", flush=True)
        time.sleep(1.2)
    except Exception as e:
        print("probe error:", type(e).__name__, e, flush=True)
    finally:
        for s in (video, control):
            if s:
                try:
                    s.close()
                except Exception:
                    pass
        try:
            server.terminate()
            server.wait(timeout=5)
        except Exception:
            server.kill()
        logf.close()
        adb("shell", "pkill -f com.genymobile.scrcpy.Server")
        adb("forward", "--remove", f"tcp:{PORT}")
        try:
            lines = LOG.read_text(encoding="utf-8", errors="replace").splitlines()
            print("--- server log (last 60) ---", flush=True)
            for ln in lines[-60:]:
                print("   ", ln, flush=True)
        except Exception as e:
            print("log read error:", e, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
