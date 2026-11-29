"""E8: calibration drift warning + device / resolution change detection.

Why this exists
---------------
The pointer model in host/pointer.py is a *measured* constant:

    d(px) = 2.03973 * N - 0.877     (STEP=2, docs/calibration.md, R2=0.999986)

It is only valid for the phone and the logical resolution it was measured on.
`scripts/calibrate.py --quick` measures a different SPEED and is a link
self-check (k≈2.15), so a small delta is expected. Three things can silently
make every tap miss:

  1. drift       -- k changes (OS update, pointer_speed, HID stack)
  2. stale       -- the formal calibration is older than N days
  3. device swap -- a different phone model or a different `wm size` override

This module is READ-ONLY with respect to the committed evidence in
`docs/calibration-*.csv/json`. Its own baseline lives in ANDROID_AGENT_HOME
(`calibration-meta.json`), so `--quick` runs can never overwrite it.

All decision logic lives in `assess()`, a pure function of its arguments, so
`scripts/e-probe.py` can assert every branch offline (inject `now` / `probe`
/ `meta`). `probe_device()` is the only part that touches adb, and it only
uses read-only `wm size` / `getprop` -- never `adb shell input`.

    python -m host.calibration_health            # print current health
    python -m host.calibration_health --record  # (re)record the baseline
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from . import config as C

_OVERRIDE = re.compile(r"Override size:\s*(\d+)x(\d+)")
_PHYSICAL = re.compile(r"Physical size:\s*(\d+)x(\d+)")

# Resolution used by the committed formal calibration.
_FORMAL_SCREEN = (C.SCREEN_W, C.SCREEN_H)


# --- read-only evidence / device probe --------------------------------------

def formal_calibration() -> dict:
    """Formal STEP=2 evidence + its timestamp (file mtime). Never writes."""
    out: dict[str, Any] = {
        "k": C.PIXELS_PER_HID_UNIT,
        "intercept": C.INTERCEPT_PX,
        "source": C.CALIBRATION_FORMAL_SOURCE,
        "screen": list(_FORMAL_SCREEN),
        "calibratedAt": None,
        "evidence": None,
    }
    for name in ("calibration-focus.csv", "calibration-results.csv"):
        p = C.ROOT / "docs" / name
        if p.is_file():
            out["calibratedAt"] = _dt.datetime.fromtimestamp(
                p.stat().st_mtime).isoformat(timespec="seconds")
            out["evidence"] = "docs/" + name
            break
    return out


def probe_device(adb: str | Path | None = None,
                 timeout: float = 8.0) -> dict | None:
    """Read-only adb: effective logical resolution + device model.

    `wm size` prints both Physical and Override lines; the Override (if any)
    is what Android actually renders at, so it wins. Returns None when adb is
    unavailable (offline / mock / phone disconnected) -- health then simply
    skips the device-change checks instead of failing the daemon.
    """
    exe = str(adb or C.ADB)
    if not Path(exe).is_file():
        return None

    def run(*args: str) -> str:
        # DEVNULL is mandatory: an inherited stdin lets `adb shell` consume the
        # MCP client's first JSON-RPC line while startup is still running.
        r = subprocess.run([exe, *args], capture_output=True, text=True,
                           timeout=timeout, errors="replace",
                           stdin=subprocess.DEVNULL)
        return r.stdout if r.returncode == 0 else ""

    try:
        size = run("shell", "wm", "size")
        m = _OVERRIDE.search(size) or _PHYSICAL.search(size)
        if not m:
            return None
        lines = run("shell", "getprop", "ro.product.model").strip().splitlines()
        return {"model": lines[0].strip() if lines else "",
                "w": int(m.group(1)), "h": int(m.group(2)),
                "probe": "adb wm size / getprop (read-only)"}
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


# --- baseline persistence (AGENT_HOME, never docs/) -------------------------

def read_meta() -> dict | None:
    p = C.CALIBRATION_META_FILE
    if not p.is_file():
        return None
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def write_meta(data: dict) -> None:
    """Atomic write, same discipline as host/intents.py._atomic_write."""
    p = C.CALIBRATION_META_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="calibration-", suffix=".json",
                               dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def make_baseline(probe: dict | None, now: _dt.datetime) -> dict:
    formal = formal_calibration()
    return {
        "model": (probe or {}).get("model", ""),
        "w": (probe or {}).get("w", C.SCREEN_W),
        "h": (probe or {}).get("h", C.SCREEN_H),
        "k": formal["k"],
        "screen": list(_FORMAL_SCREEN),
        "calibratedAt": formal["calibratedAt"] or now.isoformat(timespec="seconds"),
        "recordedAt": now.isoformat(timespec="seconds"),
        "source": formal["source"],
    }


# --- pure decision logic ----------------------------------------------------

def _age_days(calibrated_at: str | None, now: _dt.datetime) -> float | None:
    if not calibrated_at:
        return None
    try:
        t = _dt.datetime.fromisoformat(calibrated_at)
        if t.tzinfo is not None:
            t = t.astimezone().replace(tzinfo=None)
    except ValueError:
        return None
    return max(0.0, (now - t).total_seconds() / 86400.0)


def assess(k_measured: float | None = None,
           probe: dict | None = None,
           now: _dt.datetime | None = None,
           ensure_baseline: bool = True) -> dict:
    """Pure health assessment. No adb, no file reads beyond the baseline.

    `meta` is intentionally injectable via a patched read_meta in offline
    tests; here it is read from AGENT_HOME. Everything in the result is
    JSON-serialisable and safe to attach to `device_info` / `calibrate`.
    """
    now = now or _dt.datetime.now()
    formal = formal_calibration()
    meta = read_meta()
    out: dict[str, Any] = {
        "kFormal": formal["k"],
        "formalSource": formal["source"],
        "screenConfig": list(_FORMAL_SCREEN),
        "kMeasured": k_measured,
        "delta": None,
        "driftLevel": "unknown",
        "device": probe,
        "baseline": meta,
        "deviceChanged": False,
        "resolutionChanged": False,
        "ageDays": None,
        "stale": False,
        "recalibrate": False,
        "hints": [],
    }
    hints: list[str] = []

    # 1. drift (quick self-check k vs the formal STEP=2 k)
    if k_measured is not None:
        delta = float(k_measured) - formal["k"]
        out["delta"] = round(delta, 5)
        a = abs(delta)
        if a >= C.CALIBRATION_DRIFT_DELTA:
            out["driftLevel"] = "drift"
            hints.append(
                f"标定漂移明显：k 实测 {k_measured:.5f} 与正式 "
                f"{formal['k']:.5f} 相差 {delta:+.5f}，点击可能错位，"
                "请跑 scripts/calibrate-focus.py 重新标定。")
        elif a >= C.CALIBRATION_WARN_DELTA:
            out["driftLevel"] = "warn"
            hints.append(
                f"k 实测 {k_measured:.5f} 与正式 {formal['k']:.5f} 相差 "
                f"{delta:+.5f}。注意 --quick 是不同 SPEED 的链路自检值"
                "（口径不同，轻微偏差属预期）；正式复标用 "
                "scripts/calibrate-focus.py。")
        else:
            out["driftLevel"] = "ok"

    # 2. device / resolution change (a different phone or `wm size` override)
    if probe is not None:
        if (probe.get("w"), probe.get("h")) != _FORMAL_SCREEN:
            out["resolutionChanged"] = True
            hints.append(
                f"检测到分辨率 {probe.get('w')}x{probe.get('h')}，与标定时 "
                f"{_FORMAL_SCREEN[0]}x{_FORMAL_SCREEN[1]} 不符：HID 坐标 "
                "会整体偏斜，必须重新标定并同步 host/config.py 的 SCREEN_W/H。")
        if meta is None:
            if ensure_baseline:
                try:
                    meta = make_baseline(probe, now)
                    write_meta(meta)
                    out["baseline"] = meta
                    hints.append(
                        f"已记录设备基线：{meta['model'] or 'unknown'} "
                        f"{meta['w']}x{meta['h']}（存 "
                        f"{C.CALIBRATION_META_FILE.name}，不覆盖 docs/ 标定证据）。")
                except OSError:
                    pass
        else:
            if probe.get("model") and meta.get("model") and \
                    probe["model"] != meta["model"]:
                out["deviceChanged"] = True
                hints.append(
                    f"检测到换机：基线 {meta['model']} → 当前 "
                    f"{probe['model']}，不同机型的指针加速曲线不同，请重新标定。")
            if (probe.get("w"), probe.get("h")) != (meta.get("w"), meta.get("h")):
                out["resolutionChanged"] = True
                hints.append(
                    f"检测到分辨率变化：基线 {meta.get('w')}x{meta.get('h')} → "
                    f"当前 {probe.get('w')}x{probe.get('h')}，请重新标定。")

    # 3. periodic recalibration
    calibrated_at = (meta or {}).get("calibratedAt") or formal["calibratedAt"]
    age = _age_days(calibrated_at, now)
    out["ageDays"] = round(age, 2) if age is not None else None
    if age is not None and age > C.CALIBRATION_MAX_AGE_DAYS:
        out["stale"] = True
        hints.append(
            f"距上次正式标定已 {age:.1f} 天（阈值 "
            f"{C.CALIBRATION_MAX_AGE_DAYS:.0f} 天），建议定期复标。")

    out["recalibrate"] = bool(
        out["driftLevel"] == "drift" or out["deviceChanged"]
        or out["resolutionChanged"] or out["stale"])
    if not hints:
        hints.append("标定健康：设备、分辨率与 k 均与正式标定一致，无需操作。")
    out["hints"] = hints
    out["advice"] = " ".join(hints)
    return out


def startup_assess() -> dict:
    """Daemon-start check: read-only adb probe + assessment (may write baseline)."""
    return assess(probe=probe_device())


# --- CLI ---------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--record", action="store_true",
                    help="force-write the device/resolution baseline")
    ap.add_argument("--no-adb", action="store_true",
                    help="offline: skip the adb probe")
    a = ap.parse_args()
    probe = None if a.no_adb else probe_device()
    if a.record:
        write_meta(make_baseline(probe, _dt.datetime.now()))
        print(f"baseline written: {C.CALIBRATION_META_FILE}")
    print(json.dumps(assess(probe=probe, ensure_baseline=not a.record),
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
