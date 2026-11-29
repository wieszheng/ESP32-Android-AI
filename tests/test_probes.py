"""Pytest adapter for the standalone offline regression probes.

Every `scripts/*-probe.py` remains directly runnable (`python scripts/p1-probe.py`)
and keeps its own assertion counter. This file only gives CI / `pytest -q` a
uniform entry point: each probe runs in a fresh subprocess with an isolated
ANDROID_AGENT_HOME so a test can never touch real pairing keys, intents,
history or the calibration baseline.

Real-device smoke scripts are deliberately NOT listed here: they need the
ESP32 and the phone, and are run by hand (see docs/regression-2026-11-28.md).
"""
from __future__ import annotations

import glob
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# (pytest id, argv relative to ROOT). Offline-only by construction.
JOBS: list[tuple[str, tuple[str, ...]]] = [
    ("p1", ("scripts/p1-probe.py",)),
    ("p1b", ("scripts/p1b-probe.py",)),
    ("p1c", ("scripts/p1c-probe.py",)),
    ("p0-89", ("scripts/p0-89-probe.py",)),
    ("e-probe", ("scripts/e-probe.py",)),
    ("g-probe", ("scripts/g-probe.py",)),
    ("e9-offline", ("scripts/e9-hogp-check.py", "--offline")),
    ("g-stroke-mock", ("scripts/g-stroke-smoke.py", "--transport", "mock")),
    ("p0-observation", ("scripts/p0-observation-probe.py",)),
    ("p0-status", ("scripts/p0-status-probe.py",)),
    ("s-handlers", ("scripts/s-handlers-probe.py",)),
    ("d-platform", ("scripts/d-platform-probe.py",)),
    ("l1l4-architecture", ("scripts/l1l4-probe.py",)),
    ("mcp-client", ("scripts/mcp-client-smoke.py",)),
    ("mcp-degraded", ("scripts/mcp-degraded-probe.py",)),
    ("cli-vectors", ("-m", "host.cli_client", "--vectors",
                     "docs/upstream-cli-vectors.json")),
    ("setup-tools", ("scripts/setup-tools.py", "--offline", "--json")),
    ("doctor-offline", ("scripts/doctor.py", "--offline", "--json")),
]


def _run(argv: tuple[str, ...]) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["ANDROID_AGENT_TRANSPORT"] = "mock"
    env["ANDROID_AGENT_HOME"] = tempfile.mkdtemp(prefix="androidagent-pytest-")
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    cmd = [sys.executable, *(str(ROOT / a) if a.endswith(".py") or a.endswith(".json")
                            else a for a in argv)]
    return subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=300)


@pytest.mark.parametrize("job_id,argv", JOBS, ids=[j[0] for j in JOBS])
def test_offline_probe(job_id: str, argv: tuple[str, ...]) -> None:
    r = _run(argv)
    tail = (r.stdout or "").strip().splitlines()[-6:]
    assert r.returncode == 0, (
        f"{job_id} failed rc={r.returncode}\n"
        + "\n".join(tail) + "\n" + (r.stderr or "")[-800:])


def test_py_compile_all_python_sources() -> None:
    files = sorted(glob.glob(str(ROOT / "host" / "*.py"))
                   + glob.glob(str(ROOT / "scripts" / "*.py"))
                   + glob.glob(str(ROOT / "tests" / "*.py")))
    assert files
    r = subprocess.run([sys.executable, "-m", "py_compile", *files],
                       cwd=str(ROOT), capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, (r.stdout or "") + (r.stderr or "")


def test_stdio_is_utf8_under_non_utf8_locale() -> None:
    """Regression guard for cp1252 Windows CI runners.

    The daemon must emit UTF-8 bytes regardless of the process locale. A plain
    sys.stdout.write() of Chinese JSON (device_info calibration hints) used to
    raise UnicodeEncodeError and take the whole MCP stdio round trip down.
    Pin the hostile encoding explicitly so this is covered on every OS.
    """
    env = os.environ.copy()
    env["ANDROID_AGENT_TRANSPORT"] = "mock"
    env["ANDROID_AGENT_HOME"] = tempfile.mkdtemp(prefix="androidagent-cp1252-")
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "cp1252"
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "p1-probe.py")],
                       cwd=str(ROOT), env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=300)
    assert r.returncode == 0, (r.stdout or "")[-1200:] + (r.stderr or "")[-800:]
    assert "FAIL" not in (r.stdout or "")


def test_mcp_stdio_clients_decode_utf8() -> None:
    """Every script starting `python -m host` must decode stdout as UTF-8.

    The daemon emits UTF-8 bytes. A subprocess with text=True and no encoding
    uses the OS locale (cp1252 on Windows CI), which raises UnicodeDecodeError
    on Chinese replies and turns p.stdout into None.
    """
    sources = ("p1-probe.py", "p1b-probe.py", "p1-smoke.py",
               "e6-tools-smoke.py", "e7-link-stress.py",
               "g-stroke-smoke.py", "p1-reconnect-smoke.py")
    for name in sources:
        text = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        idx = text.find('"-m", "host"')
        assert idx >= 0, f"{name} no longer starts the daemon"
        assert 'encoding="utf-8"' in text[idx:idx + 400], (
            f"{name} must decode the MCP stdio stream as UTF-8")


def test_task_runner_stdio_is_utf8_under_cp1252() -> None:
    """L4's in-process orchestrator emits Chinese over stdio too.

    `_write_utf8()` writes bytes to sys.stdout.buffer, so a cp1252 locale
    (Windows CI) must not turn the goal name into UnicodeEncodeError.
    """
    env = os.environ.copy()
    env["ANDROID_AGENT_TRANSPORT"] = "mock"
    env["ANDROID_AGENT_HOME"] = tempfile.mkdtemp(prefix="androidagent-l1l4-")
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "cp1252"
    r = subprocess.run(
        [sys.executable, "-m", "host.task_runner", "--goal", "打开抖音搜索漂白"],
        cwd=str(ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=180)
    assert r.returncode == 0, (r.stdout or "")[-1200:] + (r.stderr or "")[-800:]
    assert '"goal":"打开抖音搜索漂白"' in (r.stdout or ""), \
        "Chinese goal must survive a cp1252 stdio locale"
