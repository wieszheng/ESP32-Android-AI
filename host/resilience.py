"""Automatic link recovery for the MCP daemon.

Problem: ``ReplyRouter.broken`` used to be terminal -- once the BLE link
dropped, every later command failed with ``link broken`` until the whole
daemon was restarted. On Windows the WinRT BLE stack also aborts same-process
reconnects (P0-7 phase2), so recovery must happen in a FRESH Python process.

Design:

  * ``ResilientSession`` is a drop-in replacement for any ReplyRouter. It owns
    one ``LinkBackend``. A dropped link (worker exit, ``broken`` event, command
    error/timeout) marks the link down and immediately schedules a background
    reconnect with capped backoff that runs FOREVER (never "exhausted").
  * **The MCP connection is fully decoupled from the hardware link.** A tool
    call on a down link returns an actionable error in milliseconds; the WinRT
    ACL cooldown (5 s) and cold start (13-45 s) are paid ONLY by the background
    task. The old design awaited that whole recovery loop inside ``command()``,
    which is what made the user see "waiting for cooldown" while operating.
  * A command interrupted by a drop is **never replayed** -- we cannot know
    whether the board executed it -- so the caller gets a clear "not replayed,
    retry" error. This is deliberate P0-8 safety (no double clicks).
  * ``ble`` / ``plain`` use ``WorkerBackend`` (child process running
    ``python -m host.link_worker``); ``mock`` uses ``InProcessBackend`` so the
    offline contract probe stays fully synchronous and deterministic.

K / client_id live in ANDROID_AGENT_HOME and are read by the worker process
itself; they never cross this module's protocol.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import dataclass
from typing import Any, Callable, Awaitable, Optional

from . import config as C
from . import session as S
from . import diagnostics as DG
from .session import CommandError, Reply

# --- policy -----------------------------------------------------------------

MAX_ATTEMPTS = int(os.environ.get("ANDROID_AGENT_RECONNECT_MAX", "5"))
BASE_DELAY_S = float(os.environ.get("ANDROID_AGENT_RECONNECT_DELAY", "0.4"))
MAX_DELAY_S = float(os.environ.get("ANDROID_AGENT_RECONNECT_MAX_DELAY", "8.0"))
# Windows/WinRT keeps the ACL of a hard-killed BLE worker alive for a few
# seconds. A fresh process connecting immediately gets a cached HOGP-only GATT
# database even with BluetoothCacheMode.UNCACHED, and start_notify(...0012)
# fails with BleakCharacteristicNotFoundError. Measured on real hardware:
# 0 s cooldown -> second worker fails; 5 s cooldown -> succeeds first try.
# This floor is paid ONLY by the background recovery task. A tool call NEVER
# sleeps here: `command()` returns an actionable error immediately while
# recovery continues behind it (see command() / _reconnect_loop() below).
LINK_RELEASE_S = float(os.environ.get("ANDROID_AGENT_LINK_RELEASE_S", "5.0"))
KEEPALIVE_S = float(os.environ.get("ANDROID_AGENT_KEEPALIVE", "5.0"))
REPLAY = False          # never auto-replay an interrupted device command
# Recovery used to stop for good after MAX_ATTEMPTS ("reconnect exhausted").
# A board that came back 2 minutes later was never reconnected until a human
# restarted the server. Recovery now keeps running in the background with a
# capped backoff until the link is up or close() is called.
RECOVERY_FOREVER = True
RECOVERY_MAX_DELAY_S = float(
    os.environ.get("ANDROID_AGENT_RECOVERY_MAX_DELAY", "30.0"))
# A tool call must not wait for hardware. This is the entire "cooldown while
# using it" fix: 0 s of ACL/WinRT waiting on the MCP request path.
TOOL_CALL_RECOVERY_WAIT_S = 0.0


def _recovery_delay(attempt: int, cooldown_s: float) -> float:
    """Backoff for ONE background recovery round (never a tool call).

    ``cooldown_s`` is LINK_RELEASE_S for a real BLE worker and 0 for the
    in-process mock, which has no OS-level ACL to release. Growth is capped at
    RECOVERY_MAX_DELAY_S so a board that is off for an hour still gets retried
    every 30 s instead of never.
    """
    return max(cooldown_s,
               min(RECOVERY_MAX_DELAY_S,
                   BASE_DELAY_S * (2 ** max(0, attempt - 1))))


@dataclass
class LinkState:
    transport: str = ""
    connected: bool = False
    reconnects: int = 0
    attempts: int = 0
    last_error: Optional[str] = None
    backend: str = ""
    pid: Optional[int] = None
    auto_reconnect: bool = True
    phase: str = "initializing"          # initializing|connecting|ready|recovering|down
    recovery_attempts: int = 0           # background recovery rounds
    recovery_active: bool = False        # a recovery task is running
    next_retry_s: Optional[float] = None # seconds until the next attempt

    def as_dict(self) -> dict:
        return {
            "transport": self.transport, "connected": self.connected,
            "reconnects": self.reconnects, "attempts": self.attempts,
            "last_error": self.last_error, "backend": self.backend,
            "pid": self.pid, "auto_reconnect": self.auto_reconnect,
            "phase": self.phase, "recoveryAttempts": self.recovery_attempts,
            "recoveryActive": self.recovery_active,
            "nextRetryS": self.next_retry_s,
            "diagnosis": DG.classify(
                self.last_error, connected=self.connected, phase=self.phase,
                ready=self.phase == "ready"),
            "policy": {"max_attempts": MAX_ATTEMPTS,
                       "base_delay_s": BASE_DELAY_S,
                       "max_delay_s": MAX_DELAY_S,
                       "link_release_s": LINK_RELEASE_S,
                       "keepalive_s": KEEPALIVE_S, "replay": REPLAY,
                       "recovery_forever": RECOVERY_FOREVER,
                       "recovery_max_delay_s": RECOVERY_MAX_DELAY_S,
                       "cooldown_paid_on_tool_calls": False},
        }


# --- backends ---------------------------------------------------------------

class InProcessBackend:
    """Mock transport: the session object itself, no child process."""

    backend_name = "in-process"
    # No OS-level ACL, no WinRT cold start: a reopen is instantaneous and
    # deterministic, so it MAY run on the tool-call path (offline probes).
    instant_reconnect = True
    acl_cooldown_s = 0.0

    def __init__(self, sess: S.ReplyRouter) -> None:
        self.sess = sess

    async def start(self) -> dict:
        return dict(getattr(self.sess, "status", {}))

    async def command(self, line: str, timeout: float) -> Reply:
        return await self.sess.command(line, timeout)

    async def close(self) -> None:
        await self.sess.close()

    @property
    def broken(self) -> Optional[str]:
        return getattr(self.sess, "broken", None)

    @property
    def status(self) -> dict:
        return dict(getattr(self.sess, "status", {}))

    @property
    def pid(self) -> Optional[int]:
        return None


class WorkerBackend:
    """The real GATT link, isolated in a fresh Python process."""

    backend_name = "worker"
    # A fresh process needs LINK_RELEASE_S for the old ACL to disappear and
    # 13-45 s for WinRT to enumerate. NEVER reopen this on a tool call; the
    # background recovery loop owns it.
    instant_reconnect = False
    acl_cooldown_s = LINK_RELEASE_S

    def __init__(self, transport: str) -> None:
        self.transport = transport
        self.proc: Optional[asyncio.subprocess.Process] = None
        self._waiters: dict[int, asyncio.Future] = {}
        self._cid = 0
        self._ready: Optional[asyncio.Event] = None
        self._reader_task: Optional[asyncio.Task] = None
        self._err_task: Optional[asyncio.Task] = None
        self._broken: Optional[str] = None
        self.status: dict = {}
        self.on_broken: Optional[Callable[[str], Awaitable[None]]] = None

    async def start(self) -> dict:
        env = os.environ.copy()
        env["ANDROID_AGENT_TRANSPORT"] = self.transport
        env["PYTHONPATH"] = str(C.ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        env["ANDROID_AGENT_KEEPALIVE"] = str(KEEPALIVE_S)
        self._ready = asyncio.Event()
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "host.link_worker",
            cwd=str(C.ROOT), env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        self._reader_task = asyncio.create_task(self._read_stdout())
        self._err_task = asyncio.create_task(self._read_stderr())
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=C.BLE_TIMEOUT_S + 10)
        except asyncio.TimeoutError:
            self._mark_broken("worker did not become ready")
            raise CommandError("link worker did not become ready")
        if self._broken:
            raise CommandError(f"link worker ready failed: {self._broken}")
        return dict(self.status)

    async def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                raw = await self.proc.stdout.readline()
                if not raw:
                    break
                try:
                    msg = json.loads(raw.decode("utf-8", "replace"))
                except json.JSONDecodeError:
                    continue
                event = msg.get("event")
                if event == "ready":
                    self.status = dict(msg.get("status") or {})
                    if not msg.get("ok", True):
                        self._broken = str(msg.get("error", "ready failed"))
                    if self._ready:
                        self._ready.set()
                    continue
                if event == "status":
                    self.status = dict(msg.get("data") or {})
                    continue
                if event == "broken":
                    self._mark_broken(str(msg.get("reason", "link dropped")))
                    continue
                cid = msg.get("id")
                fut = self._waiters.pop(cid, None) if cid is not None else None
                if fut and not fut.done():
                    if msg.get("failure"):
                        # In-band firmware error: return a normal failed Reply,
                        # exactly like ReplyRouter._deliver does. _cmd() will
                        # raise CommandError via require_ok(), no reconnect.
                        text = str(msg.get("text", ""))
                        fut.set_result(Reply(int(cid), False, text,
                                             str(msg.get("raw", text))))
                    elif msg.get("ok"):
                        fut.set_result(Reply(int(cid), True,
                                             str(msg.get("text", "")),
                                             str(msg.get("raw", msg.get("text", "")))))
                    else:
                        fut.set_exception(CommandError(
                            f"link broken: {msg.get('error', 'command failed')}"))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._mark_broken(f"worker stdout: {type(e).__name__}: {e}")
        finally:
            if self.proc and self.proc.returncode is None:
                pass
            self._mark_broken(f"worker exited (rc={self._rc()})")

    async def _read_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        try:
            while True:
                raw = await self.proc.stderr.readline()
                if not raw:
                    break
                sys.stderr.write("[link-worker] " + raw.decode("utf-8", "replace"))
                sys.stderr.flush()
        except (asyncio.CancelledError, Exception):
            return

    def _rc(self) -> Optional[int]:
        return self.proc.returncode if self.proc else None

    def _mark_broken(self, reason: str) -> None:
        if self._broken:
            return
        self._broken = reason
        for fut in list(self._waiters.values()):
            if not fut.done():
                fut.set_exception(CommandError(f"link broken: {reason}"))
        self._waiters.clear()
        if self._ready and not self._ready.is_set():
            self._ready.set()
        if self.on_broken:
            asyncio.create_task(self._notify(reason))

    async def _notify(self, reason: str) -> None:
        try:
            await self.on_broken(reason)      # type: ignore[misc]
        except Exception:
            pass

    async def command(self, line: str, timeout: float) -> Reply:
        if self._broken:
            raise CommandError(f"link broken: {self._broken}")
        if not self.proc or not self.proc.stdin:
            raise CommandError("link broken: worker not started")
        self._cid += 1
        cid = self._cid
        fut = asyncio.get_running_loop().create_future()
        self._waiters[cid] = fut
        try:
            self.proc.stdin.write(
                (json.dumps({"id": cid, "cmd": line}, ensure_ascii=False) + "\n")
                .encode("utf-8"))
            await self.proc.stdin.drain()
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self._waiters.pop(cid, None)
            raise CommandError(f"no reply for command {cid}: {line}")
        except (BrokenPipeError, ConnectionResetError, OSError) as e:
            self._mark_broken(f"worker pipe: {type(e).__name__}: {e}")
            raise CommandError(f"link broken: {e}")
        finally:
            self._waiters.pop(cid, None)

    async def close(self) -> None:
        if self.proc and self.proc.stdin:
            try:
                self.proc.stdin.write(b'{"op":"close"}\n')
                await self.proc.stdin.drain()
            except Exception:
                pass
        for t in (self._reader_task, self._err_task):
            if t:
                t.cancel()
        if self.proc:
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=3.0)
            except (asyncio.TimeoutError, Exception):
                try:
                    self.proc.kill()
                except Exception:
                    pass

    @property
    def broken(self) -> Optional[str]:
        return self._broken

    @property
    def pid(self) -> Optional[int]:
        return self.proc.pid if self.proc else None


# --- resilient facade -------------------------------------------------------

class ResilientSession:
    """Drop-in session with automatic, fresh-process reconnection."""

    def __init__(self, factory: Callable[[], Awaitable[Any]],
                 transport: str, auto_reconnect: bool = True) -> None:
        self._factory = factory
        self._backend: Any = None
        self.state = LinkState(transport=transport,
                               auto_reconnect=auto_reconnect)
        self._lock = asyncio.Lock()
        self._reconnect_task: Optional[asyncio.Task] = None
        self.status: dict = {}

    async def start(self) -> "ResilientSession":
        """Never let an offline board take down the caller.

        `_amain()` serves MCP over stdio in this same process. Raising here
        used to kill the server before it could answer `initialize`, which
        MCP clients report as "MCP error -32000: Connection closed". A link
        can legitimately be unavailable at startup (board off, Windows HOGP
        takeover, WinRT cold start), so stay up in a degraded state and arm
        the FOREVER background recovery loop. The MCP connection stays usable
        throughout: `link_status` reports phase / diagnosis / nextRetryS, and
        a tool call on a real (non-instant) link fails immediately with an
        actionable error instead of waiting for the hardware.
        """
        try:
            await self._open(initial=True)
        except CommandError as e:
            self.state.connected = False
            self.state.phase = "down"
            self.state.last_error = f"{type(e).__name__}: {e}"
            self._arm_recovery()
        return self

    def _arm_recovery(self) -> None:
        """Arm the forever background loop unless one is already running."""
        if not self.state.auto_reconnect:
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.create_task(
            self._reconnect_loop(self.state.last_error or "link down"))

    async def _open(self, initial: bool = False) -> None:
        """ONE connection attempt. Retries belong to `_reconnect_loop()`.

        Keeping `_open()` single-shot is what makes tool-call latency bounded:
        a real BLE worker reopen can cost 13-45 s of WinRT cold start, so it
        must never be invoked from `command()`. Only the background loop (or
        the instant in-process mock) calls it.
        """
        async with self._lock:
            if self._backend is not None and not self._backend.broken \
                    and self.state.connected:
                return
            self.state.phase = "connecting"
            self.state.attempts = 1
            backend = await self._factory()
            backend.on_broken = self._handle_broken
            try:
                st = await backend.start()
            except Exception as e:
                self.state.last_error = f"{type(e).__name__}: {e}"
                await self._retire(backend)
                self.state.connected = False
                if initial:
                    raise CommandError(
                        f"link unavailable: {self.state.last_error}")
                return
            old = self._backend
            self._backend = backend
            self.status = dict(st)
            self.state.connected = True
            self.state.phase = "ready"
            self.state.recovery_active = False
            self.state.recovery_attempts = 0
            self.state.next_retry_s = None
            self.state.backend = backend.backend_name
            self.state.pid = backend.pid
            self.state.last_error = None
            if not initial:
                self.state.reconnects += 1
            await self._retire(old)

    async def _retire(self, backend: Any) -> None:
        if backend is None:
            return
        try:
            await backend.close()
        except Exception:
            pass

    async def _handle_broken(self, reason: str) -> None:
        self.state.connected = False
        self.state.last_error = reason
        self.state.phase = "down"
        if not self.state.auto_reconnect:
            return
        self._arm_recovery()

    async def _reconnect_loop(self, reason: str) -> None:
        """FOREVER background recovery. All cooldowns are paid HERE.

        The old loop ran MAX_ATTEMPTS times then wrote "reconnect exhausted",
        after which a board that came back minutes later was never reconnected
        until a human restarted the server. That was the "MCP connected but
        board offline" bug. Recovery now keeps retrying with a capped backoff
        until connected or close(). `command()` never awaits this task.
        """
        round_no = 0
        try:
            while RECOVERY_FOREVER and self.state.auto_reconnect:
                if self.state.connected:
                    return
                round_no += 1
                self.state.recovery_attempts = round_no
                self.state.recovery_active = True
                self.state.phase = "recovering"
                backend = self._backend
                cooldown = float(getattr(backend, "acl_cooldown_s",
                                         LINK_RELEASE_S))
                delay = _recovery_delay(round_no, cooldown)
                self.state.next_retry_s = round(delay, 2)
                await asyncio.sleep(delay)
                if not self.state.auto_reconnect or self.state.connected:
                    return
                self.state.next_retry_s = None
                self.state.phase = "connecting"
                try:
                    await self._open()
                except Exception as e:
                    self.state.last_error = f"{type(e).__name__}: {e}"
                if self.state.connected:
                    return
                self.state.phase = "recovering"
        except asyncio.CancelledError:
            raise
        except Exception as e:                       # noqa: BLE071 - never die
            self.state.last_error = f"{type(e).__name__}: {e}"
        finally:
            self.state.recovery_active = False
            self.state.next_retry_s = None
            if not self.state.connected:
                self.state.phase = "down"

    async def command(self, line: str,
                      timeout: float = C.COMMAND_TIMEOUT_S) -> Reply:
        if self._backend is None or self._backend.broken or not self.state.connected:
            instant = bool(getattr(self._backend, "instant_reconnect", False))
            if instant:
                # In-process mock: no ACL, no WinRT cold start. A single
                # instantaneous reopen keeps the offline contract deterministic
                # and costs nothing on the tool-call path.
                await self._open()
            else:
                # Real BLE worker: NEVER pay the 5 s ACL cooldown or 13-45 s
                # WinRT cold start inside a tool call. Arm the forever loop
                # and return an actionable error NOW; link_status shows the
                # recovery phase. This is the "waiting for cooldown while
                # using it" fix.
                self._arm_recovery()
                diag = DG.classify(self.state.last_error, connected=False,
                                   phase=self.state.phase, ready=False)
                raise CommandError(DG.decorate(
                    f"link down: {self.state.last_error or 'board not connected'}",
                    diag))
        if self._backend is None or self._backend.broken:
            raise CommandError(DG.decorate(
                f"link down: {self.state.last_error or 'not connected'}"))
        try:
            reply = await self._backend.command(line, timeout)
            self.status = dict(self._backend.status)
            return reply
        except CommandError as e:
            if "link broken" in str(e).lower() or "no reply" in str(e).lower():
                await self._handle_broken(str(e))
                raise CommandError(DG.decorate(
                    f"{e}; link recovery started, command NOT replayed -- retry"))
            raise
        except Exception as e:
            await self._handle_broken(f"{type(e).__name__}: {e}")
            raise

    async def close(self) -> None:
        self.state.auto_reconnect = False
        if self._reconnect_task is not None and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except (asyncio.CancelledError, Exception):
                pass
        await self._retire(self._backend)
        self._backend = None
        self.state.connected = False
        self.state.phase = "down"
        self.state.recovery_active = False
        self.state.next_retry_s = None

    def link_state(self) -> dict:
        d = self.state.as_dict()
        d["status"] = dict(self.status)
        return d

    # Offline test hook: inject a link drop to exercise recovery deterministically.
    async def simulate_drop(self, reason: str = "simulated drop") -> None:
        if isinstance(self._backend, InProcessBackend):
            self._backend.sess.broken = reason
        if hasattr(self._backend, "_mark_broken"):
            self._backend._mark_broken(reason)
        else:
            await self._handle_broken(reason)


# --- factory ----------------------------------------------------------------

async def connect(transport: str | None = None) -> ResilientSession:
    t = (transport or C.TRANSPORT).lower()
    if t == "mock":
        async def factory():
            return InProcessBackend(S.MockSession())
    elif t in ("ble", "plain"):
        async def factory():
            return WorkerBackend(t)
    else:
        raise ValueError(f"unknown transport {t!r} (expected ble | plain | mock)")
    return await ResilientSession(factory, t).start()
