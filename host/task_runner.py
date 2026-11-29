"""L4: goal-driven orchestration in ONE process, with no JSON hand-crafting.

Why this exists (2026-11-29 first real-device task): the external Agent drove
the daemon through a file-polling JSON bridge -- write `cmd/NNN.json`, poll
`out/NNN.json`, save a PNG, look at it, repeat. That is not an architecture,
it is a human in the loop with extra latency. The 28 MCP tools are stateless
single calls, so all orchestration (goal -> milestones -> observation ->
assertion -> retry) lived outside the runtime.

`TaskRunner` moves that loop INTO the runtime process:
  * `python -m host.task_runner --plan goal.json` -- one command, one BLE cold
    start, the whole goal executed with stable frames, exact bounds, evidence
    assertions and automatic link recovery.
  * `python -m host.task_runner --interactive` -- JSON-lines step stream on
    stdin; "decide the next step -> send ONE line -> get ONE result", no file
    bridge, no polling, no hand-written RPC envelopes.
  * `python -m host.task_runner --goal "打开抖音搜索漂白"` -- a built-in plan.

The 28 MCP tools are intentionally NOT extended: p1/p1b/p1c/s-handlers probes
hard-assert `len(TOOLS) == 28`. TaskRunner is a separate process entry that
calls `Runtime.call()` directly. Firmware untouched, adb stays read-only, all
input remains BLE HID.

Plans are plain JSON:
  {"goal": "...", "milestones": [{"name": "...", "steps": [{...}]}]}
A step is a DeviceSession spec: action / target selector / expect assertions /
on_fail policy. `docs/task-plan-douyin.json` is a worked example.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, Optional

from . import config as C
from .device_session import DeviceSession
from .screen_source import ScreenSource
from .ui_hierarchy import UiHierarchy


def _write_utf8(stream, text: str) -> None:
    """Same UTF-8-byte stdio discipline as the MCP daemon (CI cp1252)."""
    buf = getattr(stream, "buffer", None)
    if buf is not None:
        buf.write(text.encode("utf-8"))
        buf.flush()
    else:
        stream.write(text)
        stream.flush()


def emit(obj: dict) -> None:
    _write_utf8(sys.stdout, json.dumps(obj, ensure_ascii=False,
                                       separators=(",", ":")) + "\n")


def read_utf8_line() -> bytes:
    """Mirror of `_write_utf8`: decode stdin as UTF-8 bytes, not OS locale."""
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        return buf.readline()
    return sys.stdin.readline().encode("utf-8", "replace")


def log(msg: str) -> None:
    _write_utf8(sys.stderr, f"[task-runner] {msg}\n")


# --- built-in goal -----------------------------------------------------------
# NOTE: selectors, never eyeballed pixels. The first real-device attempt failed
# precisely because coordinates came from a vision model instead of bounds.
DOUYIN_PLAN: dict = {
    "goal": "打开抖音搜索漂白",
    "milestones": [
        {"name": "launcher", "steps": [
            {"action": "press_button", "button": "HOME",
             "expect": [{"type": "always"}]},
        ]},
        {"name": "open-douyin", "done_when": [
            {"type": "focus_contains", "value": "aweme"}],
         "steps": [
            # If the icon is on this page, this step satisfies done_when and
            # the two folder fallbacks below are skipped entirely.
            {"action": "tap", "target": {"text": "抖音"},
             "expect": [{"type": "focus_contains", "value": "aweme"}],
             "on_fail": "continue"},
            {"action": "tap", "target": {"text": "常用应用"},
             "expect": [{"type": "node_present", "text": "抖音"}],
             "on_fail": "continue", "optional": True},
            {"action": "tap", "target": {"text": "抖音"},
             "expect": [{"type": "focus_contains", "value": "aweme"}],
             "on_fail": "abort"},
        ]},
        {"name": "search", "steps": [
            {"action": "tap", "target": {"text": "搜索"},
             "expect": [{"type": "always"}]},
            {"action": "paste_text", "text": "漂白",
             "expect": [{"type": "always"}]},
            {"action": "press_key", "key": "enter",
             "expect": [{"type": "stable"}]},
        ]},
    ],
}


def load_plan(path: str | None, goal: str | None) -> dict:
    if path:
        p = Path(path)
        if not p.is_file():
            raise ValueError(f"plan file not found: {p}")
        plan = json.loads(p.read_text(encoding="utf-8"))
    elif goal:
        if "抖音" in goal and "漂白" in goal:
            plan = dict(DOUYIN_PLAN)
            plan["goal"] = goal
        else:
            raise ValueError(f"no built-in plan for goal {goal!r}; use --plan")
    else:
        raise ValueError("pass --plan FILE or --goal TEXT")
    if not isinstance(plan.get("milestones"), list):
        raise ValueError("plan needs a `milestones` list")
    return plan


class TaskRunner:
    """Executes a plan through an in-process Runtime (no stdio RPC)."""

    def __init__(self, plan: dict, runtime: Any, *,
                 session: Optional[DeviceSession] = None,
                 max_wall_s: float = C.TASK_MAX_WALL_S) -> None:
        self.plan = plan
        self.rt = runtime
        self.session = session
        self.max_wall_s = max_wall_s
        self.results: list[dict] = []
        self._started = 0.0

    def _ensure_session(self) -> DeviceSession:
        if self.session is not None:
            return self.session
        # Reuse the L3 session the Runtime already built (same observation
        # store, same screen/ui objects) instead of constructing a second one.
        existing = getattr(self.rt, "device_session", None)
        if existing is not None:
            self.session = existing
            return existing
        mock = bool(getattr(self.rt, "mock", False))
        screen = ScreenSource(self.rt.frames, self.rt.scrcpy)
        ui = UiHierarchy(mock=mock)
        self.session = DeviceSession(
            self.rt.call, self.rt.observations, screen, ui,
            self.rt._link_status)
        return self.session

    async def run(self) -> dict:
        started = time.monotonic()
        sess = self._ensure_session()
        goal = self.plan.get("goal", "")
        log(f"goal={goal!r} milestones={len(self.plan['milestones'])}")
        ok = True
        aborted: str | None = None
        for mi, milestone in enumerate(self.plan["milestones"], 1):
            if time.monotonic() - started > self.max_wall_s:
                aborted, ok = "wall-clock budget exhausted", False
                break
            mname = milestone.get("name", f"milestone-{mi}")
            done_when = milestone.get("done_when")
            mresults: list[dict] = []
            for step in milestone.get("steps", []):
                # Goal-driven, not script-driven: as soon as this milestone's
                # objective is satisfied, stop issuing its remaining steps.
                # This is what makes folder/swipe fallbacks harmless.
                if done_when:
                    reached = await sess.assert_(done_when, timeout_s=0)
                    if reached["ok"]:
                        emit({"event": "milestone_satisfied", "name": mname,
                              "skipped": len(milestone["steps"]) - len(mresults)})
                        break
                if len(self.results) >= C.TASK_MAX_STEPS:
                    aborted, ok = "step budget exhausted", False
                    break
                res = await sess.step(step)
                mresults.append(res)
                self.results.append(res)
                emit({"event": "step", "milestone": mname,
                      "name": res["name"], "ok": res["ok"],
                      "attempts": len(res["attempts"])})
                if not res["ok"]:
                    policy = step.get("on_fail", "abort")
                    if step.get("optional"):
                        continue
                    if policy == "continue":
                        continue
                    if policy == "retry" and len(res["attempts"]) < sess.retry_max:
                        res2 = await sess.step(step)
                        mresults.append(res2)
                        self.results.append(res2)
                        if not res2["ok"] and policy != "continue":
                            aborted, ok = f"{mname}/{res2['name']}", False
                            break
                        continue
                    aborted, ok = f"{mname}/{res['name']}", False
                    break
            emit({"event": "milestone", "name": mname,
                  "ok": all(r["ok"] for r in mresults) if mresults else True,
                  "steps": len(mresults)})
            if aborted:
                break
        summary = {
            "goal": goal, "ok": ok, "abortedAt": aborted,
            "milestones": len(self.plan["milestones"]),
            "steps": len(self.results),
            "passed": sum(1 for r in self.results if r["ok"]),
            "elapsedS": round(time.monotonic() - started, 3),
            "transport": C.TRANSPORT,
            "session": sess.status(),
            "results": self.results,
        }
        return summary

    async def interactive(self) -> None:
        """JSON-lines step stream: one line in, one result out. No files."""
        sess = self._ensure_session()
        emit({"event": "ready", "goal": self.plan.get("goal", ""),
              "mode": "interactive", "transport": C.TRANSPORT})
        loop = asyncio.get_running_loop()
        while True:
            raw = await loop.run_in_executor(None, read_utf8_line)
            if not raw:
                break
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as e:
                emit({"event": "error", "error": f"bad JSON: {e}"})
                continue
            op = msg.get("op", "step")
            if op == "status":
                emit({"event": "status", **sess.status()})
                continue
            if op == "stop":
                break
            if op != "step":
                emit({"event": "error", "error": f"unknown op {op!r}"})
                continue
            res = await sess.step(msg.get("step", msg))
            emit({"event": "step_result", **res})


async def _main_async(args: argparse.Namespace) -> int:
    from . import daemon as D          # imported late: keeps --help offline-fast
    plan = ({"goal": "interactive", "milestones": []}
            if args.interactive and not args.plan and not args.goal
            else load_plan(args.plan, args.goal))
    rt = D.Runtime()
    await rt.start()
    runner = TaskRunner(plan, rt)
    try:
        if args.interactive:
            await runner.interactive()
            return 0
        summary = await runner.run()
        if args.dry_run:
            summary["dryRun"] = True
        emit({"event": "done", **summary})
        return 0 if summary["ok"] else 1
    finally:
        await rt.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m host.task_runner",
        description="L4 goal-driven orchestration (in-process, no JSON bridge)")
    ap.add_argument("--plan", help="path to a JSON plan")
    ap.add_argument("--goal", help="built-in goal, e.g. 打开抖音搜索漂白")
    ap.add_argument("--interactive", action="store_true",
                    help="JSON-lines step stream on stdin")
    ap.add_argument("--dry-run", action="store_true",
                    help="report only; still executes against mock transport")
    args = ap.parse_args(argv)
    try:
        return asyncio.run(_main_async(args))
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        log(f"fatal: {type(e).__name__}: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
