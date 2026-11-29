"""Actionable error classification for the MCP entry point.

Problem this solves (2026-11-29)
--------------------------------
A board that is offline used to surface as a bare ``link down`` /
``reconnect exhausted`` string. An external MCP Agent cannot act on that: it
does not know whether to retry, wait, ask the human to forget a Windows
Bluetooth device, or re-pair. The upstream esp32agent SKILL.md lists each
error and the concrete recovery action; this module brings the same idea to
our host as a *pure function* so offline probes can assert every branch.

Nothing here touches BLE, adb or the filesystem. ``classify()`` maps an error
string plus link state into a JSON-safe diagnosis with:

  code       stable machine-readable id
  phase      where the link is (initializing/connecting/cooldown/ready/down)
  retryable  whether retrying the SAME command is safe (REPLAY=False)
  action     one short instruction the Agent can follow or relay to the human
  hint       why this happens (WinRT / BTHPORT / ACL / adb)

The ``retryable`` flag is deliberately conservative: a command interrupted by
a drop is NEVER replayed (P0-8), so callers are told to re-observe first.
"""
from __future__ import annotations

import re
from typing import Any

# Ordered: first match wins. SPECIFIC rules come first -- a broad pattern
# like `timeout` (board_offline) would otherwise swallow the more actionable
# `worker ready failed` / `ACL cooldown` cases. The same failure appears with
# different wording from bleak, WinRT and our worker, so patterns stay broad.
_RULES: list[tuple[str, str, bool, str, str]] = [
    ("hogp_takeover", r"hogp|takeover|standard hid|cached|forget|蓝牙鼠标|接管|"
                      r"forget this device|BTHPORT", True,
     "在系统蓝牙设置里「忘记/忽略 ESP32 Agent 948C」，等板子重新广播后自动重连",
     "Windows BTHPORT 把板子缓存成系统 HID 鼠标，CLI GATT 服务不再可见"),
    ("not_paired", r"not paired|pairing window|配对|PAIR|key|client_id", True,
     "给板子重新上电，在 3 分钟配对窗口内执行 pair（unpair-cli 只清 CLI 配对）",
     "CLI 会话密钥或 client_id 缺失/过期，或配对窗口已关闭"),
    ("worker_cold_start", r"did not become ready|worker ready failed|"
                          r"cold start|link worker", True,
     "等待后台自愈（无需重启 MCP、无需重新 Trust）；板子恢复后会自动连回",
     "独立 link_worker 子进程冷启动超时，常与 WinRT/ACL 释放竞态叠加"),
    ("acl_cooldown", r"cooldown|ACL|release|release_s|冷却", True,
     "等待后台冷却完成后自动重连；不要重复点击 Trust 或重启 server",
     "硬杀 BLE worker 后 Windows 蓝牙栈残留 ACL，需 LINK_RELEASE_S 让 GATT 刷新"),
    ("adb_offline", r"adb|screencap|device offline|no devices|uiautomator", True,
     "检查 adb 设备在线（adb devices）、USB/无线调试与屏幕是否点亮",
     "取帧/UI 树依赖 adb 只读通道，与 BLE 链路相互独立"),
    ("board_offline", r"unreachable|not found|scan|no device|扫描|找不到|"
                      r"advertis|TimeoutError|timeout", True,
     "确认板子已上电、Android HOGP 已连、电脑蓝牙已开；链路会在后台持续自动重试",
     "板子未在广播，或 WinRT 冷启动扫描耗时 13–45 s"),
    ("link_broken", r"link broken|broken|disconnect|dropped|not connected|"
                    r"reconnect|link down|link unavailable", True,
     "先重新 screenshot 取新 observation，再重发该动作（原命令不会被重放）",
     "链路中断，在飞命令按 P0-8 一律不重放"),
    ("startup_initializing", r"starting|initializing|not ready|still starting",
     True, "MCP 已可用，硬件在后台启动；稍后重试或先查 link_status",
     "握手与设备初始化已解耦，此状态不代表连接失败"),
]

_CODES = {r[0] for r in _RULES}


def classify(error: str | None, *, connected: bool = False,
             phase: str | None = None, ready: bool = True) -> dict:
    """Map an error/link state into an actionable, JSON-safe diagnosis."""
    text = (error or "").strip()
    low = text.lower()
    if connected and not text:
        return {"code": "ok", "phase": phase or "ready", "retryable": False,
                "action": "", "hint": "", "error": None}
    if not text:
        code = "startup_initializing" if not ready else "board_offline"
        base = next(r for r in _RULES if r[0] == code)
        return {"code": code, "phase": phase or "down", "retryable": True,
                "action": base[3], "hint": base[4], "error": None}
    match = next((r for r in _RULES if re.search(r[1], low)), None)
    if match is None:
        return {"code": "unknown", "phase": phase or "down",
                "retryable": True,
                "action": "先查 device_status / link_status，再重新 screenshot 观察后重试",
                "hint": "未归类的链路错误；保留原始错误文本", "error": text}
    return {"code": match[0], "phase": phase or "down",
            "retryable": match[2], "action": match[3], "hint": match[4],
            "error": text}


def decorate(error: str, diag: dict | None = None) -> str:
    """Human/Agent-readable error text: original + code + actionable step."""
    d = diag or classify(error)
    parts = [error]
    if d.get("code") and d["code"] != "unknown":
        parts.append(f"[{d['code']}]")
    if d.get("hint"):
        parts.append(d["hint"])
    if d.get("action"):
        parts.append("处理：" + d["action"])
    return " | ".join(parts)


def instructions() -> str:
    """`initialize.instructions`: the loop, in the protocol itself.

    The upstream esp32agent CLI puts the loop in initialize.instructions, in
    every tool description and in SKILL.md. We do the same so an external MCP
    Agent gets the contract even if it never reads docs/agent-rules.md.
    """
    return (
        "Drives a real Android phone through an ESP32 BLE HID board. "
        "Loop: device_status -> screenshot -> decide ONE action -> execute it "
        "with the observation_id from that screenshot -> screenshot again and "
        "check the result before the next step. Never chain several taps blind. "
        "screenshot waits for the UI to settle and returns stable/stale "
        "evidence: if stable=false or a STALE warning is present, do NOT act "
        "on that frame; wait and screenshot again. Coordinates are physical "
        "pixels of the returned image. Input is BLE HID only; adb is read-only. "
        "Type ASCII with type_text, Chinese/Unicode with paste_text. "
        "If a tool returns a diagnosis, follow its `action` (e.g. forget the "
        "board in Windows Bluetooth settings) instead of retrying blindly; an "
        "interrupted command is never replayed, so re-observe first. "
        "The MCP connection stays usable while the board is offline: check "
        "link_status for the current phase and the background recovery state."
    )


def from_state(state: Any) -> dict:
    """Build a diagnosis from a ResilientSession-style link state object."""
    d = state.as_dict() if hasattr(state, "as_dict") else dict(state or {})
    err = d.get("last_error") or d.get("lastError")
    return classify(str(err) if err else None,
                    connected=bool(d.get("connected")),
                    phase=d.get("phase"),
                    ready=bool(d.get("connected")))


CODES = frozenset(_CODES | {"ok", "unknown"})
