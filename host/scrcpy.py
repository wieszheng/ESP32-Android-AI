"""scrcpy v3.3.1 low-latency video + Unicode clipboard for the host runtime.

Why this exists
---------------
`adb exec-out screencap -p` costs several hundred ms per call and blocks the
agent loop. scrcpy-server streams continuous H.264 over `adb forward`; ffmpeg
decodes it in the background and we keep only the newest frame, so
`screenshot` becomes a memory read instead of a fresh capture.

Iron rules preserved
--------------------
* adb / scrcpy ONLY look at the phone (video frames) and carry clipboard
  DATA. No `adb shell input`, no scrcpy INJECT_* control messages, and the
  SET_CLIPBOARD `paste` flag stays 0. Every real action -- including the
  Ctrl+V that performs the paste -- is a BLE HID report from the ESP32.
* `cleanup=false`: scrcpy's CleanUp.unlinkSelf() deletes the pushed jar, which
  caused the mysterious "jar missing / Aborted rc=134" failures in probing.
* `max_size=0`: no downscale. pointer.py's calibration lives in physical
  pixels (1080x2376); a scaled frame would silently mis-aim every tap.
* `raw_stream=true`: removes dummy byte / device meta / codec meta / frame
  meta, leaving a bare Annex-B stream ffmpeg demuxes with `-f h264`.

Wire formats (scrcpy v3.3.1, verified against upstream source)
--------------------------------------------------------------
tunnel_forward=true: the server listens on localabstract:scrcpy and accepts
sockets in order video -> audio -> control (audio=false here: video, control).
SET_CLIPBOARD (type 9): type(1B) + sequence(8B BE) + paste(1B) +
length(4B BE) + UTF-8 text. sequence must be > 0 (SEQUENCE_INVALID == 0).
"""
from __future__ import annotations

import glob
import io
import os
import shutil
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from PIL import Image

from . import config as C
from .session import CommandError

_JPEG_SOI = b"\xff\xd8"
_JPEG_EOI = b"\xff\xd9"
_SET_CLIPBOARD = 9

# Resolved once: probing every candidate spawns a process each time.
_FFMPEG_CACHE: Any = False  # False = not resolved yet


def _ffmpeg_works(exe: str) -> bool:
    """A bundled loader (e.g. JianyingPro's 473 KB ffmpeg.exe) fails outside
    its install directory; only accept binaries that actually execute."""
    try:
        r = subprocess.run([exe, "-hide_banner", "-version"],
                           capture_output=True, timeout=10,
                           stdin=subprocess.DEVNULL)
        return r.returncode == 0
    except Exception:
        return False


def _ffmpeg_candidates() -> list[str]:
    out: list[str] = []
    override = os.environ.get("ANDROID_AGENT_FFMPEG", "").strip()
    if override:
        out.append(override)
    local = C.ROOT / "tools" / "ffmpeg" / (
        "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    out.append(str(local))
    which = shutil.which("ffmpeg")
    if which:
        out.append(which)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "")
        if base:
            out += sorted(glob.glob(str(
                Path(base) / "JianyingPro" / "Apps" / "*" / "ffmpeg.exe")),
                reverse=True)
    return out


def find_ffmpeg() -> str | None:
    """Explicit override -> project-local static build -> PATH -> known installs."""
    global _FFMPEG_CACHE
    if _FFMPEG_CACHE is not False:
        return _FFMPEG_CACHE
    found = None
    for exe in _ffmpeg_candidates():
        if Path(exe).is_file() and _ffmpeg_works(exe):
            found = exe
            break
    _FFMPEG_CACHE = found
    return found


class ScrcpySession:
    """Owns the adb-forwarded scrcpy server, ffmpeg decoder and control socket.

    `start()` returns immediately: a daemon supervisor thread brings the link
    up and sets `_ready`. `latest_frame()` / `set_clipboard()` are the only
    entry points the rest of the runtime uses; both are thread-safe.
    """

    def __init__(self, adb: str | Path | None = None, mock: bool = False,
                 log_path: str | Path | None = None) -> None:
        self.adb = str(adb or C.ADB)
        self.mock = mock
        # Optional server log: lets a smoke test assert "Device clipboard set".
        self._log_path = str(log_path) if log_path else None
        self._logf = None
        self.enabled = bool(C.SCRCPY_ENABLED) and not mock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._started = False
        self._error: str | None = None
        self._ffmpeg: str | None = None
        self._latest: tuple[bytes, int, int, float, float] | None = None
        self._frames = 0
        self._sequence = 0
        # L2: a short ring of recent frame *fingerprints* (64px grey thumbnail
        # + luma + timestamp). `latest_frame()` still returns only the newest
        # PNG for the 28-tool contract; ScreenSource uses this history to
        # decide whether the UI has stopped animating. Kept tiny on purpose:
        # 8 x 64x64 bytes = 32 KiB, never full-size PNGs.
        self._fp_history: list[tuple[bytes, float, float, int]] = []
        self._fp_seq = 0
        # E8: remember the *original* decoder resolution. `_accept` resizes
        # non-matching frames so taps still have a usable image, but a silently
        # stretched frame would hide a device/resolution change. Expose both
        # the raw size and a hint via status().
        self._source_resolution: tuple[int, int] | None = None
        self._resolution_mismatch = False
        self._server_proc: subprocess.Popen | None = None
        self._ff_proc: subprocess.Popen | None = None
        self._video_sock: socket.socket | None = None
        self._control_sock: socket.socket | None = None

    # --- lifecycle -----------------------------------------------------------
    def start(self) -> None:
        if self._started:
            return
        self._started = True
        if not self.enabled:
            self._error = "disabled (mock mode or ANDROID_AGENT_SCRCPY=0)"
            return
        ff = find_ffmpeg()
        if not ff:
            self._error = ("ffmpeg not found -- set ANDROID_AGENT_FFMPEG or "
                           "place a static build at tools/ffmpeg/ffmpeg.exe")
            return
        if not C.SCRCPY_SERVER_FILE.is_file():
            self._error = f"scrcpy-server missing: {C.SCRCPY_SERVER_FILE}"
            return
        if not Path(self.adb).is_file():
            self._error = f"adb missing: {self.adb}"
            return
        self._ffmpeg = ff
        threading.Thread(target=self._supervisor, name="scrcpy",
                         daemon=True).start()

    def close(self) -> None:
        self._stop.set()
        self._teardown()

    # --- adb helpers ---------------------------------------------------------
    def _adb(self, *args: str, timeout: float = 20) -> subprocess.CompletedProcess:
        # Python subprocess args never go through Git Bash path conversion, so
        # /data/local/tmp/... stays intact (unlike calling adb from a shell).
        # stdin=DEVNULL keeps `adb shell` from consuming the MCP stdio pipe
        # (the daemon's own stdin) during startup.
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
        raise RuntimeError(f"scrcpy socket connect failed: {last}")

    def _supervisor(self) -> None:
        try:
            self._adb("forward", "--remove", f"tcp:{C.SCRCPY_PORT}")
            self._adb("forward", f"tcp:{C.SCRCPY_PORT}", "localabstract:scrcpy")
            # Re-push on every start: a device reboot or /data/local/tmp wipe
            # can remove the jar. 90 KB is negligible.
            self._adb("push", str(C.SCRCPY_SERVER_FILE), C.SCRCPY_DEVICE_JAR)

            args = " ".join([
                C.SCRCPY_VERSION, "log_level=info",
                "video=true", "audio=false", "video_codec=h264",
                f"max_size={C.SCRCPY_MAX_SIZE}",
                f"video_bit_rate={C.SCRCPY_BIT_RATE}",
                f"max_fps={C.SCRCPY_MAX_FPS}",
                "tunnel_forward=true", "control=true",
                "raw_stream=true",
                "clipboard_autosync=false",
                f"power_on={'true' if C.SCRCPY_POWER_ON else 'false'}",
                "cleanup=false",
            ])
            cmd = (f"CLASSPATH={C.SCRCPY_DEVICE_JAR} app_process / "
                   f"com.genymobile.scrcpy.Server {args}")
            # Keep `adb shell` in the foreground: on this device a backgrounded
            # app_process is killed as soon as the shell session ends.
            if self._log_path:
                self._logf = open(self._log_path, "wb")
            # stdin MUST NOT be inherited. When the parent's stdin is already
            # at EOF (a non-interactive agent or smoke runner), `adb shell`
            # ends the session immediately and kills app_process with rc=1,
            # with an empty log -- a very misleading "no frames" symptom.
            self._server_proc = subprocess.Popen(
                [self.adb, "shell", cmd],
                stdin=subprocess.DEVNULL,
                stdout=self._logf or subprocess.DEVNULL,
                stderr=self._logf or subprocess.DEVNULL)

            # `adb forward` accepts the local TCP connection immediately even
            # when the device-side LocalServerSocket is not listening yet.
            # Connecting too early yields mismatched / empty sockets (video
            # gets 0 bytes and the server exits rc=1). Verified on the OPPO:
            # a short startup delay makes video -> control line up correctly.
            time.sleep(1.2)
            deadline = time.time() + C.SCRCPY_CONNECT_TIMEOUT_S
            self._video_sock = self._connect(deadline)     # 1st accept = video
            self._control_sock = self._connect(deadline)   # 2nd accept = control

            assert self._ffmpeg is not None
            # Two hard-won ffmpeg details (verified against a real capture):
            #  * -fflags nobuffer / -flags low_delay make this build emit ZERO
            #    frames on a piped raw-H.264 input -- do not add them.
            #  * the default probe size makes the demuxer wait for much more
            #    data before emitting anything; -probesize 32768 gives true
            #    streaming output while stdin is still open.
            self._ff_proc = subprocess.Popen(
                [self._ffmpeg, "-hide_banner", "-loglevel", "error",
                 "-probesize", "32768",
                 "-f", "h264", "-i", "pipe:0",
                 "-an", "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "3",
                 "pipe:1"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL)

            self._ready.set()
            pump = threading.Thread(target=self._pump_video, daemon=True)
            reader = threading.Thread(target=self._read_frames, daemon=True)
            pump.start()
            reader.start()
            pump.join()
            reader.join()
        except Exception as e:
            self._error = f"{type(e).__name__}: {e}"
        finally:
            self._teardown()

    def _pump_video(self) -> None:
        sock, ff = self._video_sock, self._ff_proc
        if sock is None or ff is None or ff.stdin is None:
            return
        try:
            while not self._stop.is_set():
                try:
                    data = sock.recv(65536)
                except socket.timeout:
                    continue
                if not data:
                    break
                ff.stdin.write(data)
                ff.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                ff.stdin.close()
            except Exception:
                pass

    def _read_frames(self) -> None:
        ff = self._ff_proc
        if ff is None or ff.stdout is None:
            return
        buf = b""
        while not self._stop.is_set():
            # read1() returns as soon as ANY bytes are available; read(n)
            # would block until n bytes accumulate and add a full frame of lag.
            chunk = ff.stdout.read1(65536)
            if not chunk:
                break
            buf += chunk
            while True:
                i = buf.find(_JPEG_SOI)
                if i < 0:
                    buf = b""
                    break
                j = buf.find(_JPEG_EOI, i + 2)
                if j < 0:
                    buf = buf[i:]
                    break
                jpeg = buf[i:j + 2]
                buf = buf[j + 2:]
                self._accept(jpeg)
            if len(buf) > 8 * 1024 * 1024:   # never grow unbounded
                buf = b""

    def _accept(self, jpeg: bytes) -> None:
        try:
            im = Image.open(io.BytesIO(jpeg)).convert("RGB")
            raw_size = (im.width, im.height)
            mismatch = raw_size != (C.SCREEN_W, C.SCREEN_H)
            # Safety net: coordinates must stay in physical pixel space.
            if mismatch:
                im = im.resize((C.SCREEN_W, C.SCREEN_H), Image.BILINEAR)
            out = io.BytesIO()
            im.save(out, format="PNG")
            luma = self._mean_luma(im)
            fp = self._fingerprint(im)
            with self._lock:
                self._source_resolution = raw_size
                self._resolution_mismatch = mismatch
                self._latest = (out.getvalue(), im.width, im.height,
                                luma, time.time())
                self._frames += 1
                self._fp_seq += 1
                self._fp_history.append((fp, luma, time.time(), self._fp_seq))
                if len(self._fp_history) > C.STABLE_FRAME_COUNT * 4:
                    self._fp_history.pop(0)
        except Exception:
            pass  # a corrupt frame must never kill the reader thread

    @staticmethod
    def _fingerprint(im: Image.Image) -> bytes:
        """Deterministic 64px grey thumbnail used for frame differencing."""
        g = im.convert("L")
        g.thumbnail((64, 64))
        return g.tobytes()

    @staticmethod
    def _mean_luma(im: Image.Image) -> float:
        g = im.convert("L")
        g.thumbnail((64, 64))
        px = list(g.getdata())
        return round(sum(px) / max(1, len(px)), 2)

    # --- public API ----------------------------------------------------------
    def latest_frame(self, max_age: float | None = None
                     ) -> tuple[bytes, int, int, float] | None:
        """Newest decoded frame as (png_bytes, w, h, luma), or None if stale."""
        if max_age is None:
            max_age = C.SCRCPY_FRAME_MAX_AGE_S
        with self._lock:
            cur = self._latest
        if cur is None or time.time() - cur[4] > max_age:
            return None
        return cur[0], cur[1], cur[2], cur[3]

    def frame_history(self, n: int | None = None) -> list[dict]:
        """L2: recent frame fingerprints for stability detection.

        Returns a copy so callers never race the decoder thread. Each entry is
        ``{"fingerprint": bytes, "luma": float, "at": float, "seq": int}``.
        """
        if n is None:
            n = C.STABLE_FRAME_COUNT * 4
        with self._lock:
            hist = list(self._fp_history[-n:])
        if not hist and self.mock:
            # Offline determinism: a synthetic, perfectly still UI. Real
            # hardware always has decoder frames (or none -> genuine timeout).
            fp = bytes([128]) * (64 * 64)
            now = time.time()
            hist = [(fp, 128.0, now, i + 1)
                    for i in range(C.STABLE_FRAME_COUNT)]
        return [{"fingerprint": fp, "luma": luma, "at": at, "seq": seq}
                for fp, luma, at, seq in hist]

    def clear_history(self) -> None:
        """L2: invalidate the pre-action steady window after an input."""
        with self._lock:
            self._fp_history.clear()

    def record_frame(self, png: bytes, width: int, height: int,
                     luma: float) -> None:
        """L2 test hook / fallback-source injection.

        Lets a mock or a `screencap` fallback feed the same history the H.264
        decoder uses, so ScreenSource behaves identically offline.
        """
        try:
            im = Image.open(io.BytesIO(png)).convert("RGB")
            with self._lock:
                self._fp_seq += 1
                self._fp_history.append(
                    (self._fingerprint(im), luma, time.time(), self._fp_seq))
                if len(self._fp_history) > C.STABLE_FRAME_COUNT * 4:
                    self._fp_history.pop(0)
        except Exception:
            pass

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
        sock = self._control_sock
        if sock is None:
            raise CommandError("paste_text: scrcpy control socket unavailable")
        with self._lock:
            self._sequence += 1
            seq = self._sequence
        msg = (bytes([_SET_CLIPBOARD]) + struct.pack(">Q", seq) +
               bytes([0]) + struct.pack(">I", len(raw)) + raw)
        try:
            sock.sendall(msg)
        except OSError as e:
            raise CommandError(f"SET_CLIPBOARD failed: {e}")
        return {"clipboard": "set", "bytes": len(raw), "chars": len(text),
                "sequence": seq, "paste": 0,
                "pasteKey": C.CLIPBOARD_PASTE_KEY}

    def status(self) -> dict:
        with self._lock:
            cur, frames = self._latest, self._frames
            raw, mismatch = self._source_resolution, self._resolution_mismatch
        return {
            "enabled": self.enabled, "mock": self.mock,
            "ready": self._ready.is_set(), "ffmpeg": self._ffmpeg,
            "frames": frames,
            "lastFrameAgeS": round(time.time() - cur[4], 2) if cur else None,
            "resolution": [cur[1], cur[2]] if cur else None,
            "sourceResolution": list(raw) if raw else None,
            "resolutionMismatch": mismatch,
            "calibrationHint": (
                f"视频源分辨率 {raw[0]}x{raw[1]} 与标定时 "
                f"{C.SCREEN_W}x{C.SCREEN_H} 不符：已临时缩放取帧，"
                "请重新标定并同步 host/config.py 的 SCREEN_W/H "
                "(python -m host.calibration_health)。"
                if mismatch and raw else None),
            "port": C.SCRCPY_PORT, "maxSize": C.SCRCPY_MAX_SIZE,
            "powerOn": C.SCRCPY_POWER_ON, "rawStream": True,
            "cleanup": False, "error": self._error,
        }

    # --- teardown ------------------------------------------------------------
    def _teardown(self) -> None:
        self._stop.set()
        for s in (self._video_sock, self._control_sock):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
        for p in (self._ff_proc, self._server_proc):
            if p is not None:
                try:
                    p.terminate()
                    p.wait(timeout=3)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
        # Only reach out to adb / the device if this session actually brought
        # a server up. Offline (mock / disabled) sessions must stay offline.
        if self._server_proc is None and self._video_sock is None:
            return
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
