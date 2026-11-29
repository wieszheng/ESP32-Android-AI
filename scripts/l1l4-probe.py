"""L1-L4 offline architecture probe (mock transport, no adb / no BLE).

Covers the four layers added after the first real-device task (2026-11-29):
  L1 LinkGuard      -- serialised writes, idle-only probes, half-open retry,
                       consecutive-failure threshold, no false tear-down.
  L2 ScreenSource   -- ON-DEMAND stable-frame capture (short screencap burst +
                       64px fingerprint ring, no ffmpeg/video stream), timeout
                       fallback, UI hierarchy bounds in physical pixels.
  L3 DeviceSession  -- fresh observation per step, bounds-derived targets,
                       evidence assertions, link-drop retry.
  L4 TaskRunner     -- goal -> milestones -> done_when, one process, no JSON
                       bridge; the douyin goal runs end to end.

Run: python scripts/l1l4-probe.py   (also in tests/test_probes.py)
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["ANDROID_AGENT_TRANSPORT"] = "mock"
os.environ.setdefault("ANDROID_AGENT_HOME", tempfile.mkdtemp(prefix="l1l4-"))

from host import config as C                      # noqa: E402
from host import daemon as D                      # noqa: E402
from host import resilience as R                  # noqa: E402
from host.device_session import DeviceSession     # noqa: E402
from host.frame_source import FrameSource         # noqa: E402
from host.link_guard import LinkGuard             # noqa: E402
from host.screen_source import (ScreenSource, is_stable,  # noqa: E402
                                mean_abs_delta)
from host.ui_hierarchy import UiHierarchy         # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def ck(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))


# --- L1: link guard ----------------------------------------------------------
async def l1() -> None:
    log: list[tuple[str, float]] = []

    async def flaky(cmd: str, timeout: float) -> str:
        log.append((cmd, timeout))
        if cmd == "ping" and sum(1 for c, _ in log if c == "ping") == 1:
            raise TimeoutError("one missed ping")
        return "ok"

    g = LinkGuard(flaky, idle_s=0.0, halfopen_s=0.0, retry_s=0.0, fails=3)
    await g.command("click", C.COMMAND_TIMEOUT_S)
    ck("L1 business command marked as activity",
       g.status()["idleS"] < 0.01 or g.inflight == 0, str(g.status()))
    r = await g.probe_idle()
    ck("L1 single missed ping recovered by half-open retry",
       r is None and g.failures == 0 and g.probes == 2, f"{r} {g.probes}")

    async def dead(cmd: str, timeout: float) -> str:
        raise TimeoutError("no reply")

    g2 = LinkGuard(dead, idle_s=0.0, halfopen_s=0.0, retry_s=0.0, fails=3)
    reasons = [await g2.probe_idle() for _ in range(3)]
    ck("L1 needs 3 consecutive failed rounds before broken",
       reasons[:2] == [None, None] and reasons[2] is not None
       and "consecutive" in str(reasons[2]), str(reasons))

    async def slow(cmd: str, timeout: float) -> str:
        await asyncio.sleep(0.15)
        return "ok"

    g3 = LinkGuard(slow, idle_s=0.0, halfopen_s=0.0, retry_s=0.0)
    task = asyncio.create_task(g3.command("swipe", 8.0))
    await asyncio.sleep(0.02)
    ck("L1 busy link is never probed",
       await g3.probe_idle() is None and g3.inflight == 1, str(g3.status()))
    await task
    ck("L1 all writes share one lock", "serialised" in g.status()
       and g.status()["serialised"] is True)

    # Static: the racy watchdog is gone from production.
    src = (ROOT / "host" / "link_worker.py").read_text(encoding="utf-8")
    ck("L1 old unconditional 3.0 s ping removed",
       'timeout=3.0' not in src and 'LinkGuard' in src)
    ck("L1 worker command path goes through guard",
       "guard.command(cmd" in src and "guard.run_watchdog" in src)
    ck("L1 guard status is reported in worker status event",
       '"linkGuard": guard.status()' in src)
    ck("L1 P0-8 replay policy still False", R.REPLAY is False)


# --- L2: stable frame + bounds ----------------------------------------------
async def l2() -> None:
    still = bytes([120]) * 4096
    moving = bytes([120, 200]) * 2048
    ck("L2 animation frames differ", mean_abs_delta(moving, still) > 20)
    ck("L2 identical frames have zero delta", mean_abs_delta(still, still) == 0.0)
    ck("L2 mismatched sizes never claim stability",
       mean_abs_delta(still, still[:10]) == 255.0)

    hist = [{"fingerprint": moving}] * 2 + [{"fingerprint": still}] * 3
    ok, worst = is_stable(hist, count=C.STABLE_FRAME_COUNT,
                          threshold=C.STABLE_FRAME_DIFF)
    ck("L2 stable after N consecutive similar frames", ok and worst == 0.0)
    alternating = [{"fingerprint": moving if i % 2 == 0 else still}
                   for i in range(6)]
    ok2, worst2 = is_stable(alternating, count=3, threshold=1.8)
    ck("L2 ongoing animation is never reported as stable",
       not ok2 and worst2 > 20, f"ok={ok2} worst={worst2}")
    ck("L2 insufficient history is unstable",
       not is_stable(hist[:2], count=3, threshold=1.8)[0])

    sc = ScreenSource(FrameSource(mock=True), history=lambda: hist,
                      count=3, threshold=1.8, timeout_s=0.2, poll_s=0.01)
    sf = await sc.capture_stable()
    ck("L2 capture_stable returns a stable frame",
       sf.stable and sf.reason == "stable" and sf.frame.width == C.SCREEN_W
       and sf.frame.height == C.SCREEN_H, str(sf.as_dict())[:200])
    ck("L2 StableFrame carries evidence metadata",
       {"stable", "stabilityReason", "meanFrameDelta", "frameSamples"}
       .issubset(sf.as_dict()))

    sc2 = ScreenSource(FrameSource(mock=True), history=lambda: [],
                       timeout_s=0.01, poll_s=0.001)
    sf2 = await sc2.capture_stable()
    ck("L2 no stream -> honest unstable + reason",
       not sf2.stable and sf2.reason == "no-frame-history", sf2.reason)

    # Slow wireless-adb link (real --live-loop finding, 2026-11-29): one
    # on-demand screencap can cost ~3.7 s while STABLE_FRAME_TIMEOUT_S=4.0.
    # The old sampler bailed out after 2 frames (< STABLE_FRAME_COUNT=3),
    # returning stable=false from an UNDECIDABLE state on EVERY screenshot,
    # so the external Agent never dared to act. Reproduce with a fake clock
    # and a fake frame source -- no real sleeping, no adb.
    class _SlowClock:
        def __init__(self) -> None:
            self.t = 0.0

        def __call__(self) -> float:
            return self.t

        def advance(self, dt: float) -> None:
            self.t += dt

    slow_clock = _SlowClock()
    still_src = FrameSource(mock=True)

    class _SlowFrames:
        def __init__(self) -> None:
            self.calls = 0

        def capture(self):
            self.calls += 1
            slow_clock.advance(3.7)   # one slow `adb exec-out screencap -p`
            return still_src.capture()  # deterministic still UI

    async def _no_sleep(_dt: float) -> None:
        return None

    slow_frames = _SlowFrames()
    sc3 = ScreenSource(slow_frames, count=3, threshold=1.8,
                       timeout_s=4.0, poll_s=0.06,
                       clock=slow_clock, sleep=_no_sleep)
    sf3 = await sc3.capture_stable()
    ck("L2 slow adb never returns before STABLE_FRAME_COUNT samples",
       sf3.samples >= 3 and slow_frames.calls >= 3,
       f"samples={sf3.samples} calls={slow_frames.calls} reason={sf3.reason}")
    ck("L2 slow adb still reaches stable=true",
       sf3.stable and sf3.reason == "stable",
       f"stable={sf3.stable} reason={sf3.reason} delta={sf3.mean_delta}")

    ui = UiHierarchy(mock=True)
    ck("L2 selectors yield exact physical-pixel centers",
       ui.center_of({"text": "抖音"}) == (390, 980)
       and ui.center_of({"text": "搜索"}) == (500, 230))
    ck("L2 missing selector returns None (no eyeball fallback)",
       ui.center_of({"text": "不存在"}) is None)
    ck("L2 focus is readable for assertions",
       "launcher" in ui.focus()["raw"])
    ui.apply_action("tap", {"x": 390, "y": 980})
    ck("L2 action changes mock UI state (evidence, not ok=True)",
       "aweme" in ui.focus()["raw"])

    # Real devices append a status line after the closing root, e.g.
    # "</hierarchy>UI hierchary dumped to: /dev/tty\n". ET.fromstring()
    # rejects that trailing junk; the clean offline mock tree never showed it.
    dirty = ("<?xml version='1.0' encoding='UTF-8'?><hierarchy rotation=\"0\">"
             "<node index=\"0\" text=\"抖音\" class=\"android.widget.TextView\""
             " package=\"com.example\" clickable=\"true\""
             " bounds=\"[330,900][450,1060]\"/></hierarchy>"
             "UI hierchary dumped to: /dev/tty\n").encode("utf-8")

    def fake_dump(args, timeout):
        return subprocess.CompletedProcess(args, 0, stdout=dirty, stderr=b"")

    try:
        realish = UiHierarchy(runner=fake_dump)
        n = realish.nodes()
        ck("L2 real-device dump trailing echo is stripped",
           len(n) == 1 and realish.center_of({"text": "抖音"}) == (390, 980),
           f"nodes={len(n)}")
    except Exception as e:  # noqa: BLE071
        ck("L2 real-device dump trailing echo is stripped", False, repr(e))

    # Real launcher tree: the SAME label appears on a 2x2 grid container
    # (centre 786,1006 -- the point that opened Toutiao on hardware), a plain
    # TextView label, and the actual clickable icon. index=0 used to pick the
    # container; the smallest clickable hit is the icon centre (700,980).
    launcher = ("<?xml version='1.0' encoding='UTF-8'?><hierarchy rotation=\"0\">"
                "<node index=\"0\" text=\"\" content-desc=\"文件夹：常用应用\""
                " class=\"android.widget.FrameLayout\" package=\"com.android.launcher\""
                " clickable=\"true\" bounds=\"[540,736][1032,1276]\"/>"
                "<node index=\"1\" text=\"常用应用\" content-desc=\"\""
                " class=\"android.widget.TextView\" package=\"com.android.launcher\""
                " clickable=\"false\" bounds=\"[600,1030][900,1080]\"/>"
                "<node index=\"2\" text=\"常用应用\" content-desc=\"文件夹：常用应用\""
                " class=\"android.widget.TextView\" package=\"com.android.launcher\""
                " clickable=\"true\" bounds=\"[620,900][780,1060]\"/>"
                "</hierarchy>UI hierchary dumped to: /dev/tty\n").encode("utf-8")

    def fake_launcher(args, timeout):
        return subprocess.CompletedProcess(args, 0, stdout=launcher, stderr=b"")

    real_launcher = UiHierarchy(runner=fake_launcher)
    by_desc = real_launcher.center_of({"content_desc": "文件夹：常用应用"})
    by_text = real_launcher.center_of({"text": "常用应用"})
    ck("L2 selector picks smallest clickable, not the grid container",
       by_desc == (700, 980) and by_text == (700, 980)
       and by_desc != (786, 1006), f"desc={by_desc} text={by_text}")

    # The permanent H.264/ffmpeg decoder was REMOVED. The fingerprint ring
    # now lives in ScreenSource (on-demand captures), not in scrcpy.py.
    scrcpy_src = (ROOT / "host" / "scrcpy.py").read_text(encoding="utf-8")
    ffmpeg_shim = scrcpy_src.split("def find_ffmpeg")[1].split(
        "class ScrcpySession")[0]
    ck("L2 scrcpy is control-only (no ffmpeg / H.264 / decoder)",
       '"video=false", "audio=false"' in scrcpy_src
       and "def latest_frame" in scrcpy_src
       and "_fp_history" not in scrcpy_src
       and "def frame_history" not in scrcpy_src
       and "def record_frame" not in scrcpy_src
       and "def _accept" not in scrcpy_src
       and "return None" in ffmpeg_shim)
    ss_src = (ROOT / "host" / "screen_source.py").read_text(encoding="utf-8")
    ck("L2 ScreenSource drives on-demand captures off the event loop",
       "class FrameRing" in ss_src and "def _sample_stable" in ss_src
       and "to_thread" in ss_src and "FRAME_CAPTURE_MAX_SAMPLES" in
       (ROOT / "host" / "config.py").read_text(encoding="utf-8"))
    ck("L2 soft timeout only fires after enough samples to decide",
       "enough = len(hist) >= self.count" in ss_src
       and "if enough and waited >= self.timeout_s" in ss_src
       and "if waited >= self.timeout_s or" not in ss_src)
    ck("L2 capture mode is on-demand stable screencap",
       C.FRAME_CAPTURE_MODE == "on-demand-stable-screencap")
    ck("L2 uiautomator is read-only (no input injection)",
       "exec-out\", \"uiautomator\"" in
       (ROOT / "host" / "ui_hierarchy.py").read_text(encoding="utf-8")
       and "shell input" not in
       (ROOT / "host" / "ui_hierarchy.py").read_text(encoding="utf-8"))

    # A dumpsys transition has mCurrentFocus=null but mFocusedApp still names
    # the old app. Searching the whole output used to report aweme anyway and
    # wrongly satisfy done_when. focus() must parse only the focus line.
    def dumpsys_transition(args, timeout):
        out = ("  mCurrentFocus=null\n"
               "  mFocusedApp=ActivityRecord{1 u0 "
               "com.ss.android.ugc.aweme/.MainActivity t2}\n")
        return subprocess.CompletedProcess(args, 0, stdout=out.encode(),
                                           stderr=b"")

    def dumpsys_ok(args, timeout):
        out = ("  mCurrentFocus=Window{f3f168d u0 "
               "com.android.launcher/com.android.launcher.Launcher}\n"
               "  mFocusedApp=ActivityRecord{1 u0 "
               "com.ss.android.ugc.aweme/.MainActivity t2}\n")
        return subprocess.CompletedProcess(args, 0, stdout=out.encode(),
                                           stderr=b"")

    f_null = UiHierarchy(runner=dumpsys_transition).focus()
    f_ok = UiHierarchy(runner=dumpsys_ok).focus()
    ck("L2 focus never borrows a package from mFocusedApp",
       f_null["package"] is None and "null" in f_null["raw"]
       and f_ok["package"] == "com.android.launcher",
       f"null={f_null} ok={f_ok}")


# --- L3: DeviceSession -------------------------------------------------------
async def l3() -> None:
    rt = D.Runtime()
    await rt.start()
    try:
        sess = rt.device_session
        ck("L3 Runtime wires ScreenSource + UiHierarchy + DeviceSession",
           sess is not None and isinstance(sess.screen, ScreenSource)
           and isinstance(sess.ui, UiHierarchy))
        ck("L3 device_status advertises the orchestration layers",
           "orchestration" in rt._device_status()
           and rt._device_status()["orchestration"]["layers"][0]
           == "L1-link-guard")

        r = await sess.step({
            "action": "tap", "target": {"text": "抖音"},
            "expect": [{"type": "focus_contains", "value": "aweme"}]})
        a = r["attempts"][-1]
        ck("L3 one step = observe + bounds + act + assert",
           r["ok"] and a["targetPx"] == [390, 980]
           and a["assertion"]["ok"] is True, str(a)[:250])
        ck("L3 observation refreshed immediately before the action",
           a["observation"]["observationId"].startswith("obs-")
           and a["observation"]["stable"] is True)
        ck("L3 tool ok alone is NOT success (assertion is the judge)",
           a["toolStatus"] == "ok" and "assertion" in a)

        # Explicit coordinates still validated in the physical domain.
        try:
            sess.resolve({"x": 99999, "y": 1})
            ck("L3 out-of-domain xy rejected", False, "no exception")
        except ValueError:
            ck("L3 out-of-domain xy rejected", True)

        # A failed assertion is a failed step, not a silent pass.
        bad = await sess.step({
            "action": "tap", "target": {"text": "搜索"},
            "expect": [{"type": "focus_contains", "value": "nonexistent-pkg"}]})
        ck("L3 unmet expectation fails the step",
           not bad["ok"] and "assertion" in bad["attempts"][-1])

        # Link-drop retry: injected dispatcher fails once, then recovers.
        calls = {"n": 0}

        async def flaky_call(name: str, args: dict) -> dict:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("link broken: command NOT replayed -- retry")
            return {"status": "ok", "data": {}}

        s2 = DeviceSession(flaky_call, rt.observations,
                           sess.screen, UiHierarchy(mock=True),
                           lambda: {"connected": True},
                           retry_max=3, retry_backoff_s=0.0)
        r2 = await s2.step({"action": "tap", "target": {"text": "抖音"},
                            "expect": [{"type": "always"}]})
        ck("L3 link drop triggers tool_retry and a fresh observation",
           r2["ok"] and calls["n"] == 2
           and r2["attempts"][0].get("linkRetry") is True, str(r2)[:250])

        # Recovery window must cover a real WinRT cold start: 5 s ACL cooldown
        # + >45 s cold start. The old COMMAND_TIMEOUT_S*2 = 16 s gave up first.
        state = {"t": 0.0}

        def fake_clock():
            return state["t"]

        async def fake_sleep(s):
            state["t"] += s

        s3 = DeviceSession(None, None, None, None,
                           lambda: {"connected": state["t"] >= 50.0},
                           clock=fake_clock, sleep=fake_sleep,
                           retry_backoff_s=0.8)
        ok3 = await s3.tool_retry("no reply")
        ck("L3 recovery window covers a >45 s cold start",
           ok3 and state["t"] >= 50.0, f"t={state['t']}")

        st2 = {"t": 0.0}

        def clock2():
            return st2["t"]

        async def sleep2(s):
            st2["t"] += s

        s4 = DeviceSession(None, None, None, None,
                           lambda: {"connected": False},
                           clock=clock2, sleep=sleep2, retry_backoff_s=0.8)
        ok4 = await s4.tool_retry("no reply")
        ck("L3 never-recovered link gives up within the bounded window",
           not ok4 and C.SESSION_RECOVERY_TIMEOUT_S <= st2["t"]
           <= C.SESSION_RECOVERY_TIMEOUT_S + 1.0, f"t={st2['t']}")
        src = (ROOT / "host" / "device_session.py").read_text(encoding="utf-8")
        ck("L3 tool_retry no longer uses the 16 s timeout",
           "SESSION_RECOVERY_TIMEOUT_S" in src
           and "COMMAND_TIMEOUT_S * 2" not in src)
    finally:
        await rt.close()


# --- L4: TaskRunner ----------------------------------------------------------
def l4() -> None:
    env = os.environ.copy()
    env["ANDROID_AGENT_TRANSPORT"] = "mock"
    env["ANDROID_AGENT_HOME"] = tempfile.mkdtemp(prefix="l1l4-run-")
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    r = subprocess.run(
        [sys.executable, "-m", "host.task_runner", "--goal", "打开抖音搜索漂白"],
        cwd=str(ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120)
    ck("L4 task_runner exits 0", r.returncode == 0,
       (r.stdout or "")[-300:] + (r.stderr or "")[-300:])
    events = [json.loads(l) for l in (r.stdout or "").splitlines() if l.strip()]
    done = next((e for e in events if e.get("event") == "done"), None)
    ck("L4 goal completes end to end", done is not None and done["ok"] is True,
       str(done)[:300])
    if done:
        ck("L4 all steps passed with assertions",
           done["passed"] == done["steps"] and done["steps"] == 5,
           f"{done['passed']}/{done['steps']}")
        ck("L4 done_when skips satisfied fallbacks",
           any(e.get("event") == "milestone_satisfied" for e in events))
        ck("L4 targets come from bounds, not eyeballing",
           [a.get("targetPx") for res in done["results"]
            for a in res["attempts"][-1:]][1] == [390, 980])
        ck("L4 no JSON file bridge involved",
           "cmd/" not in (r.stdout or "") and "out/" not in (r.stdout or ""))

    # Interactive: one line in, one result out.
    inp = ('{"op":"step","step":{"action":"tap","target":{"text":"抖音"},'
           '"expect":[{"type":"focus_contains","value":"aweme"}]}}\n'
           '{"op":"stop"}\n')
    r2 = subprocess.run(
        [sys.executable, "-m", "host.task_runner", "--interactive"],
        cwd=str(ROOT), env=env, input=inp, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120)
    lines = [json.loads(l) for l in (r2.stdout or "").splitlines() if l.strip()]
    ck("L4 interactive is a single-process step stream",
       any(e.get("event") == "ready" for e in lines)
       and any(e.get("event") == "step_result" and e.get("ok") for e in lines),
       str(lines)[:300])

    # 28-tool contract unchanged.
    ck("L4 28-tool MCP contract unchanged", len(D.TOOLS) == 28
       and len(D.HANDLERS) == 28)
    ck("L4 no new MCP tool for orchestration",
       not any(t["name"] in ("task_run", "task_runner") for t in D.TOOLS))
    ck("L4 firmware untouched",
       not (ROOT / "firmware" / "src" / "link_guard.cpp").exists())

    # UTF-8 must be explicit on BOTH stdio ends. A locale-decoded stdin turns
    # a Chinese UI selector into mojibake and silently resolves to None.
    for name in ("daemon.py", "task_runner.py", "link_worker.py"):
        src = (ROOT / "host" / name).read_text(encoding="utf-8")
        ck(f"L4 {name} reads stdin as UTF-8 bytes",
           "run_in_executor(None, sys.stdin.readline)" not in src
           and (".decode(\"utf-8\"" in src or "read_utf8_line" in src))


async def amain() -> None:
    await l1()
    await l2()
    await l3()
    l4()


def main() -> int:
    asyncio.run(amain())
    failed = [n for n, ok, _ in CHECKS if not ok]
    for n, ok, d in CHECKS:
        if not ok:
            print(f"FAIL {n}: {d}")
    print(f"{len(CHECKS) - len(failed)}/{len(CHECKS)} L1-L4 assertions passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
