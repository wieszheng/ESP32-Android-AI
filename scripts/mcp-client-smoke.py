#!/usr/bin/env python3
"""Acceptance test: talk to `python -m host` as a REAL MCP client over stdio.

Every other probe calls `MCPServer.handle()` in-process or builds `tools/call`
by hand. This one crosses the actual integration boundary: it launches the
server as a subprocess from an `mcpServers` config entry, speaks JSON-RPC 2.0
over UTF-8 byte pipes, matches replies by id, and asserts the MCP handshake
(initialize -> notifications/initialized -> tools/list -> tools/call).

No third-party MCP SDK: MCP over stdio IS JSON-RPC 2.0, and AGENTS.md section 2
forbids new dependencies. The client itself is deliberately dependency-free.

Usage:
  python scripts/mcp-client-smoke.py                       # offline, mock
  python scripts/mcp-client-smoke.py --transport ble      # real device
  python scripts/mcp-client-smoke.py --config PATH        # consume a real
                                                          # mcp.json entry
  python scripts/mcp-client-smoke.py --live-loop          # real-device
                                                          # observe -> act -> observe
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
DEFAULT_CONFIG = Path.home() / ".workbuddy" / "mcp.json"

# Mirrors docs/agent-rules.md. A conforming MCP client must see exactly these.
EXPECTED_TOOLS = {
    "screenshot", "tap", "longpress", "swipe", "type_text", "paste_text",
    "press_key", "press_button", "scroll", "path", "circle", "device_info",
    "calibrate", "wake",
    "history_show", "intent_list", "intent_show", "intent_save",
    "intent_delete", "intent_run", "intent_export", "intent_import",
    "device_status", "stop", "link_status", "video_status",
    "memory_recall", "memory_add",
}


def _pump(stream, out: queue.Queue) -> None:
    """Keep draining a pipe so a chatty server can never block on a full pipe."""
    try:
        for raw in iter(stream.readline, b""):
            out.put(raw)
    finally:
        out.put(None)


class McpClient:
    def __init__(self, spec: dict, env_extra: dict) -> None:
        env = os.environ.copy()
        env.update(spec.get("env") or {})
        env.update(env_extra)
        cmd = [spec.get("command") or sys.executable, *spec.get("args", [])]
        self.proc = subprocess.Popen(
            cmd, cwd=spec.get("cwd") or str(ROOT), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, bufsize=0)
        self.out_q: queue.Queue = queue.Queue()
        self.err_q: queue.Queue = queue.Queue()
        threading.Thread(target=_pump, args=(self.proc.stdout, self.out_q),
                         daemon=True).start()
        threading.Thread(target=_pump, args=(self.proc.stderr, self.err_q),
                         daemon=True).start()
        self.next_id = 1
        self.stray: list[dict] = []
        self.err_lines: list[str] = []
        self.raw_replies: list[bytes] = []

    def _drain_err(self) -> None:
        while True:
            try:
                raw = self.err_q.get_nowait()
            except queue.Empty:
                return
            if raw is not None:
                self.err_lines.append(raw.decode("utf-8", "replace").rstrip())

    def wait_ready(self, timeout: float = 90.0) -> str | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._drain_err()
            for line in self.err_lines:
                if "ready transport=" in line:
                    return line.strip()
            if self.proc.poll() is not None:
                return None
            time.sleep(0.05)
        return None

    def wait_runtime_ready(self, timeout: float = 90.0) -> bool:
        """Hardware startup is a background task; readiness is a TOOL RESULT.

        Never sleep a fixed amount and never gate `initialize` on this state.
        `device_status.startup.ready` flips once the link / video pipeline has
        been initialized, even when the board stays offline (degraded mode).
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                st = data_of(self.call("device_status", timeout=10))
                if (st.get("startup") or {}).get("ready"):
                    return True
            except Exception:
                pass
            if self.proc.poll() is not None:
                return False
            time.sleep(0.5)
        return False

    @staticmethod
    def _encode(msg: dict) -> bytes:
        return (json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
                .encode("utf-8") + b"\n")

    def notify(self, method: str, params: dict | None = None) -> None:
        msg: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.proc.stdin.write(self._encode(msg))
        self.proc.stdin.flush()

    def request(self, method: str, params: dict | None = None,
                timeout: float = 60.0) -> dict:
        mid = self.next_id
        self.next_id += 1
        msg: dict = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            msg["params"] = params
        self.proc.stdin.write(self._encode(msg))
        self.proc.stdin.flush()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                raw = self.out_q.get(timeout=min(0.5, max(0.01, remaining)))
            except queue.Empty:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"server exited rc={self.proc.returncode}: "
                                       + " | ".join(self.err_lines[-5:]))
                continue
            if raw is None:
                raise RuntimeError("stdout closed before a reply arrived")
            try:
                obj = json.loads(raw.decode("utf-8"))
            except Exception:
                self.stray.append({"raw": raw[:200]})
                continue
            if obj.get("id") != mid:
                self.stray.append(obj)
                continue
            self.raw_replies.append(raw)
            return obj
        raise TimeoutError(f"no reply for {method!r} id={mid} within {timeout}s")

    def call(self, name: str, args: dict | None = None,
             timeout: float = 60.0) -> dict:
        return self.request("tools/call", {"name": name, "arguments": args or {}},
                            timeout=timeout)

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=6)
        except Exception:
            self.proc.kill()
            self.proc.wait(timeout=5)


def text_of(reply: dict) -> str:
    parts = (reply.get("result") or {}).get("content") or []
    return "\n".join(p.get("text", "") for p in parts
                     if isinstance(p, dict) and p.get("type") == "text")


def data_of(reply: dict) -> dict:
    """Tools serialize `data` as one JSON text part (image tools: meta sans data)."""
    try:
        return json.loads(text_of(reply))
    except Exception:
        return {}


def content_types(reply: dict) -> list[str]:
    return [p.get("type", "") for p in
            (reply.get("result") or {}).get("content") or []
            if isinstance(p, dict)]


def is_error(reply: dict) -> bool:
    return bool((reply.get("result") or {}).get("isError"))


def load_spec(config_arg: str | None) -> tuple[dict, str]:
    path = (Path(config_arg).expanduser() if config_arg
            else (DEFAULT_CONFIG if DEFAULT_CONFIG.is_file() else None))
    if path is not None:
        if not path.is_file():
            raise SystemExit(f"MCP config not found: {path}")
        cfg = json.loads(path.read_text(encoding="utf-8"))
        servers = cfg.get("mcpServers") or {}
        if "androidagent" not in servers:
            raise SystemExit(f"no mcpServers.androidagent in {path}; "
                             f"found: {sorted(servers)}")
        return dict(servers["androidagent"]), str(path)
    return ({"command": sys.executable, "args": ["-m", "host"],
             "cwd": str(ROOT)}, "<builtin fallback>")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", help="path to an mcp.json (default: ~/.workbuddy/mcp.json)")
    ap.add_argument("--transport", default="mock",
                    choices=["mock", "ble", "plain"],
                    help="override ANDROID_AGENT_TRANSPORT for the server child")
    ap.add_argument("--live-loop", action="store_true",
                    help="real-device observe -> act -> observe loop (use with --transport ble)")
    args = ap.parse_args()

    spec, cfg_label = load_spec(args.config)
    env_extra = {
        "PYTHONPATH": str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", ""),
        "ANDROID_AGENT_TRANSPORT": args.transport,
    }
    if args.transport == "mock":
        # Never let an offline run touch real pairing keys / intents / history.
        env_extra["ANDROID_AGENT_HOME"] = tempfile.mkdtemp(
            prefix="androidagent-mcpclient-")

    checks: list[tuple[str, bool, str]] = []
    notes: list[str] = []

    def ck(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), str(detail)[:200]))

    client: McpClient | None = None
    try:
        client = McpClient(spec, env_extra)
        # A real MCP client fires `initialize` the instant the child is
        # spawned. Do NOT wait for a "ready" log first: that used to hide a
        # 14 s hardware-startup gate and let adb children consume the first
        # JSON-RPC line off the inherited stdin ("initialize timed out").
        t_init = time.monotonic()
        init = client.request("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "mcp-client-smoke", "version": "1.0"},
        }, timeout=5.0)
        init_latency = time.monotonic() - t_init
        ck("initialize answers within 5 s of process start (no startup gate)",
           "result" in init and init_latency < 5.0,
           f"latency={init_latency:.3f}s")
        res = init.get("result") or {}
        ck("initialize.protocolVersion", bool(res.get("protocolVersion")),
           res.get("protocolVersion", ""))
        ck("initialize.capabilities.tools", "tools" in (res.get("capabilities") or {}),
           json.dumps(res.get("capabilities"), ensure_ascii=False))
        ck("initialize.serverInfo", bool((res.get("serverInfo") or {}).get("name")),
           json.dumps(res.get("serverInfo"), ensure_ascii=False))

        # A notification has no id and MUST NOT produce a reply. Send it, then
        # ping; any id-less frame seen while waiting for ping is a protocol bug.
        stray_before = len(client.stray)
        client.notify("notifications/initialized")
        ping = client.request("ping", timeout=10)
        ck("notifications/initialized is silent",
           len(client.stray) == stray_before,
           f"stray frames: {client.stray[stray_before:]}")
        ck("ping replies", "result" in ping and "error" not in ping,
           json.dumps(ping, ensure_ascii=False)[:160])

        listing = client.request("tools/list")
        tools = (listing.get("result") or {}).get("tools") or []
        names = {t.get("name") for t in tools if isinstance(t, dict)}
        ck("tools/list returns 28 tools", len(tools) == 28, f"got {len(tools)}")
        ck("tool names match the published contract", names == EXPECTED_TOOLS,
           f"missing={sorted(EXPECTED_TOOLS - names)} extra={sorted(names - EXPECTED_TOOLS)}")
        ck("every tool has an inputSchema",
           all(isinstance(t.get("inputSchema"), dict) for t in tools), "")
        ck("every tool has a description",
           all(isinstance(t.get("description"), str) and t.get("description")
               for t in tools), "")

        # stdio is already usable; hardware boot runs in the background and
        # reports its phase through device_status.startup. The client never
        # has to guess or sleep a fixed amount.
        boot_ok = client.wait_runtime_ready(timeout=90)
        ck("background hardware boot reports ready via device_status.startup",
           boot_ok, f"stderr: {' | '.join(client.err_lines[-4:])}")
        ready = client.wait_ready(timeout=5)
        ck("server logs stdio ready promptly", ready is not None,
           ready or f"stderr: {' | '.join(client.err_lines[-6:])}")

        status = client.call("device_status")
        st = data_of(status)
        ck("device_status reachable over MCP", not is_error(status) and bool(st),
           text_of(status)[:160])
        ck("device_status.capabilities.toolCount == 28",
           (st.get("capabilities") or {}).get("toolCount") == 28,
           f"toolCount={(st.get('capabilities') or {}).get('toolCount')}")
        ck("device_status.capabilities published", bool(st.get("capabilities")), "")
        ck("device_status.orchestration published",
           "orchestration" in st, f"keys={sorted(st)[:14]}")

        if args.live_loop and args.transport != "mock":
            run_live_loop(client, ck, notes)
        else:
            run_offline_tools(client, ck, notes)

    except Exception as e:  # noqa: BLE071 - surface the failure, keep the report
        ck("client/server round trip completed", False,
           f"{type(e).__name__}: {e}")
    finally:
        if client is not None:
            client.close()

    def out(line: str) -> None:
        # AGENTS.md section 10: Windows CI runs cp1252; write UTF-8 bytes.
        buf = getattr(sys.stdout, "buffer", None)
        if buf is not None:
            buf.write((line + "\n").encode("utf-8"))
            buf.flush()
        else:
            print(line)

    passed = sum(1 for _, ok, _ in checks if ok)
    total = len(checks)
    out(f"\n--- MCP client acceptance (transport={args.transport}, "
        f"config={cfg_label}) ---")
    for name, ok, detail in checks:
        out(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))
    for note in notes:
        out(f"[NOTE] {note}")
    out(f"{passed}/{total} checks passed")
    out(json.dumps({"ok": passed == total, "passed": passed, "total": total,
                    "transport": args.transport, "config": cfg_label,
                    "notes": notes}, ensure_ascii=False))
    return 0 if passed == total else 1


def run_offline_tools(client: McpClient, ck, notes) -> None:
    shot = client.call("screenshot")
    types = content_types(shot)
    meta = data_of(shot)
    ck("screenshot content = text + image", types == ["text", "image"], str(types))
    ck("screenshot carries observationId", bool(meta.get("observationId")),
       str(meta.get("observationId"))[:40])
    ck("screenshot reports frame source", bool(meta.get("source")),
       str(meta.get("source")))
    ck("screenshot image mimeType is png",
       any(p.get("mimeType") == "image/png"
           for p in (shot.get("result") or {}).get("content") or []), "")
    # L2 stable-frame evidence is built into ScreenSource but the MCP
    # `screenshot` handler still goes through Actions.screenshot(). Report the
    # gap without failing the offline regression: it is a known finding.
    stable_keys = [k for k in meta if "stable" in k.lower() or "delta" in k.lower()]
    notes.append("screenshot stable-frame evidence: "
                 + (f"present {stable_keys}" if stable_keys
                    else "ABSENT (MCP handler bypasses ScreenSource.capture_stable)"))

    obs_id = meta.get("observationId")
    tap = client.call("tap", {"x": 300, "y": 500, "observation_id": obs_id})
    ck("tap with observation_id succeeds", not is_error(tap),
       text_of(tap)[:160])
    ck("observation binding is enforced over stdio",
       is_error(client.call("tap", {"x": 300, "y": 500,
                                    "observation_id": obs_id})),
       "second use of a consumed id must be refused")

    bad = client.call("no_such_tool")
    ck("unknown tool returns isError", is_error(bad), text_of(bad)[:120])

    cn = client.call("paste_text", {"text": "漂白测试"})
    ck("UTF-8 Chinese argument survives stdio", not is_error(cn),
       text_of(cn)[:160])
    non_ascii = any(any(b > 127 for b in r) for r in client.raw_replies)
    notes.append("server emitted non-ASCII UTF-8 bytes: " + str(non_ascii))

    ck("stop (emergency release) reachable",
       not is_error(client.call("stop")), "")
    ck("link_status reachable", not is_error(client.call("link_status")), "")


def run_live_loop(client: McpClient, ck, notes) -> None:
    """Minimal real-device loop from docs/agent-rules.md, no blind chaining."""
    st = data_of(client.call("device_status"))
    ck("device_status reports a connected board",
       bool(st.get("connected")) or bool(st.get("link", {}).get("connected")),
       f"connected={st.get('connected')} link={st.get('link')}")

    vb = data_of(client.call("video_status"))
    first = client.call("screenshot")
    m1 = data_of(first)
    ck("real screenshot has a frame source", bool(m1.get("source")),
       str(m1.get("source")))
    ck("real screenshot has physical resolution",
       bool(m1.get("width")) and bool(m1.get("height")),
       f"{m1.get('width')}x{m1.get('height')}")
    notes.append("video @ first screenshot: " + json.dumps(
        {k: vb.get(k) for k in ("ready", "frames", "lastFrameAgeS",
                                "resolution", "sourceResolution",
                                "resolutionMismatch", "error")},
        ensure_ascii=False))
    notes.append("screenshot primary path: " + (
        "scrcpy OK" if m1.get("source") == "scrcpy"
        else f"FALLBACK to {m1.get('source')} (FrameSource.capture rejected the live frame)"))
    notes.append(f"screenshot size={m1.get('width')}x{m1.get('height')} "
                 f"stableEvidence={[k for k in m1 if 'stable' in k.lower()]}")

    # The first screenshot above is taken immediately after `initialize`, which
    # is exactly what an external MCP Agent does. If scrcpy is still warming up,
    # the primary path is skipped. Wait for the decoder and re-check so a cold
    # start is not misreported as a broken scrcpy pipeline.
    deadline = time.monotonic() + 20.0
    warm = vb
    while time.monotonic() < deadline and not (
            warm.get("ready") and (warm.get("frames") or 0) > 0):
        time.sleep(0.25)
        warm = data_of(client.call("video_status"))
    ck("scrcpy decoder becomes ready",
       bool(warm.get("ready")) and (warm.get("frames") or 0) > 0,
       f"ready={warm.get('ready')} frames={warm.get('frames')}")
    m_warm = data_of(client.call("screenshot"))
    ck("screenshot uses scrcpy once the decoder is ready",
       m_warm.get("source") == "scrcpy", f"source={m_warm.get('source')}")
    notes.append("video @ warm screenshot: " + json.dumps(
        {k: warm.get(k) for k in ("ready", "frames", "lastFrameAgeS",
                                  "resolution", "sourceResolution",
                                  "resolutionMismatch")}, ensure_ascii=False))

    home = client.call("press_button", {"button": "HOME"})
    ck("press_button HOME succeeds over MCP", not is_error(home),
       text_of(home)[:160])

    second = client.call("screenshot")
    m2 = data_of(second)
    ck("a new observation is issued after acting",
       bool(m2.get("observationId")) and m2.get("observationId") != m1.get("observationId"),
       f"{str(m1.get('observationId'))[:16]} -> {str(m2.get('observationId'))[:16]}")

    link = data_of(client.call("link_status"))
    ck("link_status healthy after the action",
       bool(link.get("connected")), json.dumps(link, ensure_ascii=False)[:160])
    video = data_of(client.call("video_status"))
    ck("video pipeline has decoded frames",
       bool(video.get("decodedFrames") or video.get("frameCount")
            or video.get("frames")),
       json.dumps(video, ensure_ascii=False)[:160])


if __name__ == "__main__":
    sys.exit(main())
