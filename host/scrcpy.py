"""scrcpy control-only clipboard channel: NO ffmpeg, NO always-on video.

Why the video stream was removed (2026-11-29)
--------------------------------------------
The old runtime kept a *permanent* 30 fps H.264 pipeline: scrcpy-server +
adb forward + ffmpeg decoder + two sockets + three threads. It was the source
of several real-device failures:

* cold-start race -- the first `screenshot` after `initialize` always fell
  back to `screencap`, because no frame had been decoded yet;
* "video frozen" / 0 decoded frames after repeated restarts or a Windows
  HOGP takeover, which made `video_status` report a broken pipeline;
* an ffmpeg binary dependency (~100 MiB) and three extra OS processes that
  had to be supervised, torn down and re-resolved on every platform;
* a 30 fps *stream* consumed as a *snapshot* -- an arbitrary animation frame,
  which is exactly the "screenshot timing" bug from the first live task.

Frames are now captured ON DEMAND. `ScreenSource.capture_stable()` takes a
short burst of `adb exec-out screencap -p` frames, compares 64px grey
fingerprints and returns the last one only once the UI is still (or returns
it with `stable=false` plus evidence on timeout). No decoder, no stream, no
ffmpeg. This matches the upstream esp32agent CLI, whose `screenshot` is also
"the screen after the last action has settled".

What remains here is the scrcpy CONTROL socket, used ONLY to write clipboard
DATA (SET_CLIPBOARD, type 9, paste=0). The actual paste is a BLE HID Ctrl+V.
Verified on real hardware (OPPO PHY110 / Android 16) that scrcpy-server v3.3.1
accepts `video=false audio=false control=true` and delivers SET_CLIPBOARD.

Iron rules preserved
--------------------
* adb / scrcpy ONLY look at the phone or carry clipboard DATA. No
  `adb shell input`, no scrcpy INJECT_* control messages, paste flag stays 0.
* `cleanup=false`: CleanUp.unlinkSelf() deletes the pushed jar and caused the
  "jar missing / Aborted rc=134" failures in earlier probing.
* `clipboard_autosync=false`, `power_on=false`: waking is BLE HID `wake`'s job.
* Every adb child gets stdin=DEVNULL so MCP stdio is never consumed (§9).
* `adb forward` needs ~1.2 s before the device-side LocalServerSocket listens.

Wire format (scrcpy v3.3.1, verified against upstream source)
-------------------------------------------------------------
SET_CLIPBOARD (type 9): type(1B) + sequence(8B BE, must be > 0) +
paste(1B, =0) + length(4B BE) + UTF-8 text.
"""
from __future__ import annotations

import socket
import struct
import subprocess
import threading
import time
from pathlib import Path

from . import config as C
from .session import CommandError

_SET_CLIPBOARD = 9


def find_ffmpeg() -> str | None:
    """Deprecated compatibility shim.

    The runtime no longer decodes video, so ffmpeg is NOT required. Kept only
    so `scripts/setup-tools.py` and older probes can ask the question without
    blowing up. It always returns None; nothing in the runtime calls it.
    """
    return None


class ScrcpySession:
    """Control-only clipboard channel, started lazily in a background thread.

    `start()` returns immediately. `set_clipboard()` waits for the control
    socket (with a bounded timeout) and then writes one SET_CLIPBOARD message.
    There is no video socket, no decoder and no frame cache: `latest_frame()`
    intentionally returns None so any legacy caller falls back to screencap.
    """

    def __init__(self, adb: str | Path | None = None, mock: bool = False,
                 log_path: str | Path | None = None) -> None:
        self.adb = str(adb or C.ADB)
        self.mock = mock
        self._log_path = str(log_path) if log_path else None
        self._logf = None
        self.enabled = bool(C.SCRCPY_ENABLED) and not mock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._started = False
        self._error: str | None = None
        self._sequence = 0
        self._server_proc: subprocess.Popen | None = None
        self._control_sock: socket.socket | None = None
        # Kept for status()/diagnostics: how many clipboard writes succeeded.
        self._clipboard_writes = 0

    # --- lifecycle -----------------------------------------------------------
    def start(self) -> None:
        if self._started:
            return
        self._started = True
        if not self.enabled:
            self._error = "disabled (mock mode or ANDROID_AGENT_SCRCPY=0)"
            return
        if not C.SCRCPY_SERVER_FILE.is_file():
            self._error = f"scrcpy-server missing: {C.SCRCPY_SERVER_FILE}"
            return
        if not Path(self.adb).is_file():
            self._error = f"adb missing: {self.adb}"
            return
        threading.Thread(target=self._supervisor, name="scrcpy-control",
                         daemon=True).start()

    def close(self) -> None:
        self._stop.set()
        self._teardown()

    # --- adb helpers ---------------------------------------------------------
    def _adb(self, *args: str, timeout: float = 20) -> subprocess.CompletedProcess:
        # stdin=DEVNULL keeps `adb shell` from consuming the MCP stdio pipe.
        return subprocess.run([self.adb, *args], capture_output=True,
                              text=True, timeout=timeout, errors="replace",
                              stdin=subprocess.DEVNULL)

    def _connect(self, deadline: float) -> socket.socket:
        last: Exception | None = None
        while time.time() < deadline and not self._stop.is_set():
            try:
                s = socket.create_connection(("127.0.0.1", C.SCRCPY_PORT),
                                             timeout=1.5)
                s.settimeout(1.0)
                return s
            except OSError as e:
                last = e
                time.sleep(0.2)
        raise RuntimeError(f"scrcpy control socket connect failed: {last}")

    def _supervisor(self) -> None:
        try:
            self._adb("forward", "--remove", f"tcp:{C.SCRCPY_PORT}")
            self._adb("forward", f"tcp:{C.SCRCPY_PORT}", "localabstract:scrcpy")
            # Re-push on every start: a device reboot or /data/local/tmp wipe
            # can remove the jar. 90 KB is negligible.
            self._adb("push", str(C.SCRCPY_SERVER_FILE), C.SCRCPY_DEVICE_JAR)

            # video=false/audio=false: the FIRST accept is the control socket.
            # No H.264 elementary stream, no ffmpeg, no raw_stream flag.
            args = " ".join([
                C.SCRCPY_VERSION, "log_level=info",
                "video=false", "audio=false", "control=true",
                "tunnel_forward=true", "cleanup=false",
                "clipboard_autosync=false",
                f"power_on={'true' if C.SCRCPY_POWER_ON else 'false'}",
            ])
            cmd = (f"CLASSPATH={C.SCRCPY_DEVICE_JAR} app_process / "
                   f"com.genymobile.scrcpy.Server {args}")
            # Keep `adb shell` in the foreground: on this device a backgrounded
            # app_process is killed as soon as the shell session ends.
            if self._log_path:
                self._logf = open(self._log_path, "wb")
            self._server_proc = subprocess.Popen(
                [self.adb, "shell", cmd],
                stdin=subprocess.DEVNULL,
                stdout=self._logf or subprocess.DEVNULL,
                stderr=self._logf or subprocess.DEVNULL)

            # `adb forward` accepts local TCP immediately even when the
            # device-side LocalServerSocket is not listening yet.
            time.sleep(1.2)
            sock = self._connect(time.time() + C.SCRCPY_CONNECT_TIMEOUT_S)
            # scrcpy sends one dummy byte on the first accepted socket. Drain
            # it defensively; a short timeout is fine if it never arrives.
            try:
                sock.recv(1)
            except socket.timeout:
                pass
            with self._lock:
                self._control_sock = sock
            self._ready.set()
        except Exception as e:
            self._error = f"{type(e).__name__}: {e}"
            self._ready.set()   # unblock waiters so they get the real error
        finally:
            # The supervisor thread owns the server process lifetime; do NOT
            # tear down here or the control socket dies immediately.
            pass

    # --- public API ----------------------------------------------------------
    def latest_frame(self, max_age: float | None = None):
        """No video stream exists any more. Always None -> on-demand capture."""
        return None

    def set_clipboard(self, text: str) -> dict:
        """Write Unicode text to the phone clipboard. NEVER injects input."""
        raw = text.encode("utf-8")
        if len(raw) > C.SCRCPY_CLIPBOARD_MAX_BYTES:
            raise CommandError(
                f"clipboard text too long ({len(raw)} > "
                f"{C.SCRCPY_CLIPBOARD_MAX_BYTES} bytes)")
        if self.mock:
            return {"mock": True, "clipboard": "set", "bytes": len(raw),
                    "chars": len(text), "paste": 0,
                    "pasteKey": C.CLIPBOARD_PASTE_KEY}
        if not self.enabled:
            raise CommandError("paste_text: scrcpy is disabled (no Unicode path)")
        if not self._ready.wait(C.SCRCPY_CONNECT_TIMEOUT_S):
            raise CommandError(
                f"paste_text: scrcpy control channel not ready: "
                f"{self._error or 'timeout'}")
        with self._lock:
            sock = self._control_sock
            self._sequence += 1
            seq = self._sequence
        if sock is None:
            raise CommandError(
                f"paste_text: scrcpy control socket unavailable: "
                f"{self._error or 'not connected'}")
        msg = (bytes([_SET_CLIPBOARD]) + struct.pack(">Q", seq) +
               bytes([0]) + struct.pack(">I", len(raw)) + raw)
        try:
            sock.sendall(msg)
        except OSError as e:
            raise CommandError(f"SET_CLIPBOARD failed: {e}")
        self._clipboard_writes += 1
        return {"clipboard": "set", "bytes": len(raw), "chars": len(text),
                "sequence": seq, "paste": 0,
                "pasteKey": C.CLIPBOARD_PASTE_KEY}

    def status(self) -> dict:
        with self._lock:
            writes = self._clipboard_writes
            sock = self._control_sock
        return {
            "enabled": self.enabled, "mock": self.mock,
            "ready": self._ready.is_set() and sock is not None,
            "mode": C.FRAME_CAPTURE_MODE,
            "video": False,               # no H.264 stream at all
            "ffmpeg": None,               # no decoder dependency
            "frames": 0, "decodedFrames": 0, "lastFrameAgeS": None,
            "capture": "on-demand adb screencap + stable-frame sampling",
            "clipboardWrites": writes,
            "resolution": [C.SCREEN_W, C.SCREEN_H],
            "sourceResolution": [C.SCREEN_W, C.SCREEN_H],
            "resolutionMismatch": False,
            "calibrationHint": None,
            "port": C.SCRCPY_PORT, "maxSize": C.SCRCPY_MAX_SIZE,
            "powerOn": C.SCRCPY_POWER_ON,
            "cleanup": False, "error": self._error,
        }

    # --- teardown ------------------------------------------------------------
    def _teardown(self) -> None:
        self._stop.set()
        with self._lock:
            sock = self._control_sock
            self._control_sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        if self._server_proc is not None:
            try:
                self._server_proc.terminate()
                self._server_proc.wait(timeout=3)
            except Exception:
                try:
                    self._server_proc.kill()
                except Exception:
                    pass
        try:
            self._adb("shell", "pkill", "-f",
                      "com.genymobile.scrcpy.Server", timeout=8)
        except Exception:
            pass
        try:
            self._adb("forward", "--remove", f"tcp:{C.SCRCPY_PORT}")
        except Exception:
            pass
        if self._logf is not None:
            try:
                self._logf.close()
            except Exception:
                pass
            self._logf = None
