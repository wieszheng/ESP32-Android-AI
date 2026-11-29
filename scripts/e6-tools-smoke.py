#!/usr/bin/env python3
"""E6: real-device end-to-end smoke for intent_* / paste_text / video_status.

Why this exists
---------------
The 24 MCP tools (26 after the G group, 28 after P0-3) were previously covered mostly by
offline probes. This script drives the REAL daemon (`python -m host`, default `ble` encrypted CLI)
over stdio and exercises the write-side / Unicode / video paths against the
phone and board:

  * `intent_save` / show / list / export / import / run / delete (full cycle)
  * `paste_text`: short Chinese, 1200-char Chinese long text, MULTI-LINE
    text (LF/TAB), emoji, and the P0-9 rejection of NUL / over-long input
  * `type_text`: ASCII-only boundary (Chinese must be refused)
  * `video_status`: control-only clipboard channel, on-demand capture mode,
    NO ffmpeg / NO video stream (legacy tool name)
  * `history_show`, `device_info`, `link_status`
  * disabled-paste apps: the clipboard DATA is still written even when the
    focused view refuses Ctrl+V (verified via the scrcpy server log)

Iron rules
----------
* adb is READ-ONLY here (`dumpsys input`, `dumpsys power`). Every real input
  action -- including `press_button HOME` and `Ctrl+V` -- goes out as a BLE
  HID report from the ESP32. This script never issues `adb shell input`.
* Before pasting, `press_button HOME` returns to the launcher so a stray
  Ctrl+V cannot type into a random app. The launcher is itself a
  "paste-disabled" surface: the clipboard is set but the text does not appear.
* Test intents use a unique per-run name and are deleted in `finally`, so a
  real `intents.json` is never polluted.

    python scripts/e6-tools-smoke.py                      # ble (production)
    python scripts/e6-tools-smoke.py --transport plain    # no PAIR window
    python scripts/e6-tools-smoke.py --interactive       # visible paste check
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from host import config as C  # noqa: E402
from host.validate import MAX_TEXT_LEN  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def ck(name: str, cond, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))
    print(("  PASS  " if cond else "  FAIL  ") + name +
          (f"  [{detail}]" if detail and not cond else ""), flush=True)


def adb(*args: str, timeout: float = 20.0) -> str:
    try:
        r = subprocess.run([str(C.ADB), *args], capture_output=True,
                           text=True, timeout=timeout, errors="replace")
        return (r.stdout + r.stderr).strip()
    except Exception as e:
        return f"{type(e).__name__}: {e}"


class Daemon:
    """A stdio MCP conversation with the real daemon."""

    def __init__(self, env: dict) -> None:
        self.p = subprocess.Popen(
            [sys.executable, "-m", "host"], cwd=str(ROOT), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1,
            encoding="utf-8", errors="replace")
        self.q: queue.Queue = queue.Queue()
        self._id = 0
        self.stderr: list[str] = []
        self.stray: list = []
        threading.Thread(target=self._pump, daemon=True).start()
        threading.Thread(target=self._err, daemon=True).start()

    def _pump(self) -> None:
        assert self.p.stdout
        for line in self.p.stdout:
            line = line.strip()
            if line.startswith("{"):
                self.q.put(json.loads(line))

    def _err(self) -> None:
        assert self.p.stderr
        for line in self.p.stderr:
            self.stderr.append(line.rstrip())

    def wait_ready(self, timeout: float = 120.0) -> bool:
        """The BLE worker + WinRT GATT discovery can take >45 s on a cold
        link. Wait for the daemon's stderr 'ready' line before sending the
        first JSON-RPC request, otherwise a late reply is mis-consumed by a
        later tool call and the whole run reports a bogus failure."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if any("ready transport=" in x for x in self.stderr):
                return True
            if self.p.poll() is not None:
                return False
            time.sleep(0.2)
        return False

    def send(self, method: str, params: dict | None = None,
             timeout: float = 60.0) -> dict:
        self._id += 1
        mid = self._id
        msg = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            msg["params"] = params
        assert self.p.stdin
        self.p.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.p.stdin.flush()
        deadline = time.time() + timeout
        while True:
            rem = deadline - time.time()
            if rem <= 0:
                raise RuntimeError(f"no reply for {method} id={mid}")
            try:
                obj = self.q.get(timeout=rem)
            except queue.Empty:
                raise RuntimeError(f"no reply for {method} id={mid}")
            if obj.get("id") == mid:
                return obj
            # A late reply from an earlier timed-out request must never be
            # mistaken for this call's result.
            self.stray.append(obj.get("id"))

    def tool(self, name: str, args: dict | None = None,
             expect_error: bool = False, timeout: float = 60.0) -> dict:
        r = self.send("tools/call",
                      {"name": name, "arguments": args or {}}, timeout)
        res = r.get("result", {})
        if res.get("isError"):
            txt = res.get("content", [{}])[0].get("text", "")
            if expect_error:
                return {"isError": True, "text": txt}
            raise RuntimeError(f"{name}: {txt}")
        content = res.get("content", [])
        return json.loads(content[0]["text"]) if content else {}

    def close(self) -> None:
        try:
            if self.p.stdin:
                self.p.stdin.close()
        except Exception:
            pass
        try:
            self.p.wait(timeout=8)
        except Exception:
            self.p.kill()


def start_daemon(env: dict, attempts: int = 3) -> tuple[Daemon | None, int, str]:
    """Cold-start with WinRT ACL-release retries.

    A daemon that just closed (or a killed worker) leaves the Windows BLE ACL
    alive for a few seconds; the very next fresh worker can time out in
    GetGattServicesAsync even with BluetoothCacheMode.UNCACHED. Retry after a
    short cooldown instead of reporting a false E6/E7 failure.
    """
    last = ""
    for i in range(1, attempts + 1):
        d = Daemon(env)
        if d.wait_ready(120.0):
            return d, i, ""
        last = " | ".join(d.stderr[-6:])
        d.close()
        if i < attempts:
            print(f"  daemon cold start failed (attempt {i}); "
                  f"cooling down 8 s for WinRT ACL release…", flush=True)
            time.sleep(8.0)
    return None, attempts, last


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--transport", default="ble",
                    choices=["ble", "plain"])
    ap.add_argument("--address", default="", help="pin the board BLE address")
    ap.add_argument("--wait-video", type=float, default=20.0,
                    help="seconds to wait for the first decoded scrcpy frame")
    ap.add_argument("--interactive", action="store_true",
                    help="pause before a visible paste into a text field")
    a = ap.parse_args()
    LIVE = True   # both ble and plain are real-device transports

    env = os.environ.copy()
    env["ANDROID_AGENT_TRANSPORT"] = a.transport
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    # ble needs the real long-lived key; plain can use an isolated home.
    home = tempfile.mkdtemp(prefix="androidagent-e6-")
    if a.transport != "ble":
        env["ANDROID_AGENT_HOME"] = home
    if a.address:
        env["ANDROID_AGENT_BLE_ADDRESS"] = a.address
    log = Path(tempfile.gettempdir()) / f"androidagent-e6-scrcpy-{os.getpid()}.log"
    if log.exists():
        log.unlink()
    env["ANDROID_AGENT_SCRCPY_LOG"] = str(log)

    tag = f"e6smoke_{os.getpid()}"
    name_a, name_b = tag + "_a", tag + "_b"
    print(f"=== E6 tools smoke transport={a.transport} tag={tag} ===", flush=True)
    print(f"scrcpy log: {log}", flush=True)
    if LIVE:
        print("注意：将写手机剪贴板并经 BLE HID 按 Ctrl+V；"
              "脚本会先 press_button HOME 回到主屏，避免粘进随机输入框。", flush=True)
        time.sleep(2.0)

    d: Daemon | None = None
    try:
        d, tries, err = start_daemon(env)
        if d is None:
            ck("daemon ready (ACL cooldown retries)", False, err)
            raise RuntimeError("daemon failed to start after retries: "
                               + err[-300:])
        ck("daemon ready (ACL cooldown retries)", True, f"attempts={tries}")
        init = d.send("initialize", {}, timeout=60.0)
        ck("initialize", init["result"]["serverInfo"]["name"] == "androidagent")

        tools = d.send("tools/list")["result"]["tools"]
        ck("tools/list == 28", len(tools) == 28, str(len(tools)))

        info = d.tool("device_info")
        ck("device_info cmd ok", info.get("cmd") == "ok", str(info)[:200])
        ck("device_info exposes calibration health",
           isinstance(info.get("calibration"), dict))
        st = d.tool("link_status")
        ck("link_status connected", st.get("connected") is True, str(st)[:200])

        if LIVE:
            inp = adb("shell", "dumpsys", "input")
            ck("Android HID Mouse present", "ESP32 Agent" in inp and "Mouse" in inp,
               inp[:200])
            ck("Android HID Keyboard present", "Keyboard" in inp, inp[:200])

        # --- video_status: control-only clipboard channel, NO video stream --
        # The H.264/ffmpeg decoder was removed. `video_status` is a legacy
        # tool name that now reports the on-demand capture policy. There are
        # no frames to wait for; at most we wait for the control socket.
        vs = {}
        deadline = time.time() + a.wait_video
        while time.time() < deadline:
            vs = d.tool("video_status")
            if vs.get("ready") or vs.get("error"):
                break
            time.sleep(0.5)
        ck("video_status enabled", vs.get("enabled") is True, str(vs)[:220])
        ck("video_status reports NO ffmpeg decoder",
           vs.get("ffmpeg") is None and vs.get("video") is False,
           str(vs)[:220])
        ck("video_status reports on-demand capture mode",
           vs.get("mode") == C.FRAME_CAPTURE_MODE
           and vs.get("captureMode") == C.FRAME_CAPTURE_MODE,
           str(vs.get("mode")))
        ck("video_status keeps physical resolution",
           vs.get("resolution") == [C.SCREEN_W, C.SCREEN_H],
           str(vs.get("resolution")))
        ck("no decoded frames (on-demand screencap instead)",
           vs.get("frames", 0) == 0 and vs.get("decodedFrames", 0) == 0,
           str(vs.get("frames")))

        # --- type_text: ASCII-only boundary ---------------------------------
        bad = d.tool("type_text", {"text": "中文"}, expect_error=True)
        ck("type_text refuses Chinese (ASCII-only)",
           bad.get("isError") is True and "paste_text" in bad.get("text", ""),
           str(bad)[:200])
        typed = d.tool("type_text", {"text": "hello-123"})
        ck("type_text typed ASCII", typed.get("typed") == 9, str(typed))

        # --- paste_text: short / long / multiline / emoji --------------------
        # HOME is a BLE HID action (never adb input) and keeps Ctrl+V harmless.
        if LIVE:
            d.tool("press_button", {"button": "HOME"})
        cases = [
            ("short Chinese", "中文测试 hello", 1),
            ("long Chinese", "中文长文本" * 200, 1),       # 1000 chars
            ("multiline", "第一行\n第二行\t带制表符\n第三行", 3),
            ("emoji + CJK", "测试 emoji 🚀 ✅ 完毕", 1),
        ]
        seq_prev = 0
        for label, text, lines in cases:
            out = d.tool("paste_text", {"text": text}, timeout=60.0)
            clip = out.get("clipboard", {})
            ck(f"paste_text {label}: chars", out.get("chars") == len(text),
               f"{out.get('chars')} vs {len(text)}")
            ck(f"paste_text {label}: utf8 bytes",
               clip.get("bytes") == len(text.encode("utf-8")),
               str(clip.get("bytes")))
            ck(f"paste_text {label}: lines", out.get("lines") == lines,
               str(out.get("lines")))
            ck(f"paste_text {label}: Ctrl+V", out.get("pasteKey") == "ctrl+v",
               str(out.get("pasteKey")))
            ck(f"paste_text {label}: paste flag 0", clip.get("paste") == 0,
               str(clip.get("paste")))
            seq = clip.get("sequence", 0)
            if LIVE:
                ck(f"paste_text {label}: sequence increments",
                   isinstance(seq, int) and seq > seq_prev,
                   f"{seq_prev} -> {seq}")
                seq_prev = seq
        ck("paste_text long text is not ASCII-only",
           d.tool("paste_text", {"text": "长" * 20}).get("ascii_only") is False)

        for label, bad_text in [("NUL", "a\x00b"),
                                ("overlong", "x" * (MAX_TEXT_LEN + 1))]:
            out = d.tool("paste_text", {"text": bad_text}, expect_error=True)
            ck(f"paste_text refuses {label}", out.get("isError") is True,
               str(out)[:200])

        # Clipboard DATA is written even when the focused view refuses paste.
        if LIVE:
            try:
                srvlog = log.read_text(encoding="utf-8", errors="replace")
                ck("scrcpy log: Device clipboard set",
                   "Device clipboard set" in srvlog, srvlog[-300:].replace("\n", " | "))
            except Exception as e:
                ck("scrcpy log readable", False, f"{type(e).__name__}: {e}")
            print("  禁用粘贴的 App / 主屏：剪贴板 DATA 已写入但 Ctrl+V 不插入文本，"
                  "属预期；需要可见粘贴请把光标放进可编辑输入框后重跑 --interactive。",
                  flush=True)

        # --- intent_* full cycle -------------------------------------------
        steps = [
            {"action": "wait", "ms": 50},
            {"action": "screenshot"},
            {"action": "wait", "ms": 50},
        ]
        saved = d.tool("intent_save", {
            "name": name_a, "steps": steps,
            "prompt": "E6 冒烟测试", "hints": ["中文提示"]}).get("intent", {})
        ck("intent_save returns steps", len(saved.get("steps", [])) == 3,
           str(saved)[:200])
        ck("intent_save keeps Chinese prompt",
           saved.get("prompt") == "E6 冒烟测试", str(saved.get("prompt")))
        ck("intent_show reads back",
           d.tool("intent_show", {"name": name_a}).get("name") == name_a)
        ck("intent_list contains recipe",
           name_a in d.tool("intent_list").get("intents", []))

        exported = d.tool("intent_export").get("data", "")
        ck("intent_export is JSON", name_a in exported)
        imported = exported.replace(name_a, name_b, 1)
        imp = d.tool("intent_import", {"data": imported})
        ck("intent_import adds renamed recipe", name_b in imp.get("added", []),
           str(imp)[:200])

        dry = d.tool("intent_run", {"name": name_a, "dry_run": True})
        ck("intent_run dry_run ok", dry.get("ok") is True and dry.get("dry_run") is True,
           str(dry)[:200])
        ck("intent_run dry_run has no device result",
           all("args" in e for e in dry.get("executed", [])), str(dry)[:200])
        live = d.tool("intent_run", {"name": name_a, "max_steps": 3},
                      timeout=90.0)
        ck("intent_run live ok", live.get("ok") is True, str(live)[:220])
        ck("intent_run executed 3 harmless steps",
           live.get("ran") == 3, str(live.get("ran")))

        hist = d.tool("history_show", {"limit": 50}).get("history", [])
        ck("history_show recorded device calls", len(hist) >= 3, str(len(hist)))

        # --- interactive visible-paste check (human判据) ---------------------
        if a.interactive and LIVE:
            print("\n[interactive] 请在手机上打开一个可编辑输入框并把光标放进去，"
                  "然后回到这里按 Enter …", flush=True)
            try:
                input()
            except EOFError:
                pass
            d.tool("paste_text", {"text": "E6 可见粘贴验证 ✅"})
            shot = d.tool("screenshot")
            ck("interactive screenshot is a real frame",
               shot.get("source") in ("scrcpy", "screencap") and
               shot.get("width") == C.SCREEN_W, str(shot)[:200])
            print("  人工判据：输入框里应出现「E6 可见粘贴验证 ✅」；"
                  "若未出现，说明该 App 禁用了粘贴（剪贴板数据仍已写入）。", flush=True)

    except Exception as e:
        ck("E6 smoke ran to completion", False, f"{type(e).__name__}: {e}")
    finally:
        # Never leave test recipes behind in the real intents.json.
        if d is not None:
            for n in (name_a, name_b):
                try:
                    d.tool("intent_delete", {"name": n}, expect_error=True,
                           timeout=15.0)
                except Exception:
                    pass
            try:
                left = d.tool("intent_list", timeout=15.0).get("intents", [])
                ck("test intents cleaned up",
                   name_a not in left and name_b not in left, str(left))
            except Exception:
                pass
            d.close()

    bad = [c for c in CHECKS if not c[1]]
    print(f"\n{len(CHECKS) - len(bad)}/{len(CHECKS)} E6 tools-smoke checks passed")
    if d is not None and d.stderr:
        print("--- daemon stderr (tail) ---")
        for line in d.stderr[-8:]:
            print("   ", line)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
