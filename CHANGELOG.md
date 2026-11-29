# Changelog

All notable changes to this project are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Version numbers track `host/config.py::SERVER_VERSION` / `pyproject.toml`.

## [Unreleased]

### Changed

- **Removed the always-on H.264/ffmpeg video pipeline (2026-11-29)**. The
  runtime used to keep `scrcpy-server` + `adb forward` + an ffmpeg decoder +
  a video socket + three threads alive at 30 fps and consume that *stream* as
  a *snapshot*. That produced a cold-start race (the first `screenshot`
  always fell back to `screencap`), "0 decoded frames" after a Windows HOGP
  takeover, a ~100 MiB ffmpeg binary dependency, and arbitrary animation
  mid-frames. `host/scrcpy.py` is now a **CONTROL-ONLY** clipboard channel
  (`video=false audio=false control=true`); `latest_frame()` returns None and
  `find_ffmpeg()` is a no-op shim. Frames are captured **ON DEMAND** via
  `adb exec-out screencap -p` in `host/screen_source.py`: a short burst is
  compared by 64px grey fingerprint and returned only once N consecutive
  frames are stable, otherwise with `stable=false` + a `STALE` warning.
  Captures run in `asyncio.to_thread` so a screenshot never blocks the MCP
  stdio loop. `video_status` is kept as a legacy tool name (28-tool contract
  unchanged) and now reports the capture mode + control-channel health.
  `setup-tools.py --check` reports ffmpeg as `skipped / not required`.
  Historical `scrcpy-smoke.py` / `scrcpy-probe.py` are marked LEGACY.

### Added

- **`initialize.instructions` + actionable errors (2026-11-29)**. The
  observe -> one action -> confirm loop is now embedded in the MCP protocol
  itself (following the upstream `esp32agent mcp` design), including
  "do not act when `stable=false`". `host/diagnostics.py` is a pure-function
  classifier mapping `link down` / HOGP takeover / missing pairing / WinRT
  cold start / ACL cooldown / adb offline into
  `{code, phase, retryable, action, hint}`. `tools/call` errors append a
  `{"diagnosis": ...}` content part; `link_status` carries the same object
  plus `phase` / `recoveryActive` / `recoveryAttempts` / `nextRetryS`.
  MCP `screenshot` now exposes `ScreenSource.capture_stable()` evidence
  (`stable`, `stabilityReason`, `meanFrameDelta`, `frameSamples`,
  `settledSeconds`, `captureMode`) instead of a blind screencap.

### Fixed

- **On-demand screenshot no longer stalls forever on a slow adb link
  (2026-11-29)**. `ScreenSource._sample_stable()` needs
  `STABLE_FRAME_COUNT=3` consecutive frames before `is_stable()` can decide
  anything, but its wall-clock `STABLE_FRAME_TIMEOUT_S=4.0` fired after only
  2 frames on wireless adb (~3.7-7.5 s per `screencap`), returning
  `stable=false / unsettled-on-timeout / frameSamples=2` from an UNDECIDABLE
  state on EVERY screenshot -- combined with `initialize.instructions`'s
  "do not act when stable=false", the external Agent could never act.
  Measured on real hardware: before `{"stable": false, "frameSamples": 2,
  "settledSeconds": 7.464}`; after `{"stable": true,
  "stabilityReason": "stable", "meanFrameDelta": 0.182,
  "frameSamples": 3, "settledSeconds": 22.622}`. The soft timeout is now
  enforced only after `count` samples exist; `FRAME_CAPTURE_MAX_SAMPLES=12`
  remains the hard ceiling. Guards: `l1l4-probe.py` 53 -> 56 (fake slow
  clock + fake frame source, plus a static no-regression assertion),
  `mcp-client-smoke.py` 29 -> 30 offline and 28 -> 29 live-loop (both assert
  `frameSamples >= STABLE_FRAME_COUNT`). Full regression: ruff clean,
  pytest 22/22 normal + cp1252, all 18 offline probes green.
  No firmware change, no 28-tool contract change, adb still read-only.

- **"Waiting for cooldown while using it" and "MCP connected but board
  permanently offline" (2026-11-29)**. `ResilientSession.command()` used to
  `await` the whole reconnect loop inside a tool call, so the 5 s WinRT ACL
  cooldown and 13-45 s cold start were paid on the request path; and
  `_reconnect_loop()` gave up forever after `MAX_ATTEMPTS` with
  `reconnect exhausted`, so a board that came back minutes later was never
  reconnected without a human restart. Now `RECOVERY_FOREVER` runs a capped
  backoff in the background until connected or `close()`, tool calls NEVER
  wait for hardware (`TOOL_CALL_RECOVERY_WAIT_S=0`), real `WorkerBackend`s
  are never reopened on a tool call, and a down link returns an actionable
  error immediately while recovery continues. `LinkState` gained
  `phase` / `recoveryActive` / `nextRetryS` / `diagnosis` and
  `policy.cooldown_paid_on_tool_calls=False`. OS-level ACL cooldown and HOGP
  takeover remain facts, but are paid only in the background and explicitly
  diagnosed; the MCP connection no longer closes, times out or degrades
  permanently because of them. Guards: `mcp-degraded-probe.py` 12 -> 25,
  `p0-89-probe.py` 81 -> 83, `mcp-client-smoke.py` 26 -> 29,
  `l1l4-probe.py` 51 -> 53, `p1c-probe.py` 56 -> 58, `e-probe.py` 84 -> 86,
  `d-platform-probe.py` 42 -> 44. No firmware change, no 28-tool contract
  change, adb still read-only.

- **MCP `initialize` no longer times out (2026-11-29)**: after the
  offline-board fix, clients reported `MCP initialize timed out for
  "custom-mcp:androidagent"`. Two layered causes, both on the handshake
  path: (1) `daemon._amain()` awaited `Runtime.start()` (a 13-45 s BLE
  cold start / WinRT HOGP takeover) BEFORE entering the stdio read loop;
  (2) during that wait, `subprocess.run` helpers in
  `calibration_health.py` / `frame_source.py` / `scrcpy.py` inherited the
  daemon's stdin, so `adb shell` consumed the client's first `initialize`
  line -- the server then blocked forever on an empty pipe. Measured:
  mock 0.38 s vs ble never answered; a second `initialize` 20 s later was
  answered instantly. Aligned with both reference projects
  (`shenlan-ai/esp32-android-agent` reuses a running workbench; upstream
  `esp32agent mcp` connects on demand): `_amain()` now enters the read
  loop immediately, `Runtime.boot()` initializes hardware in a background
  task, `device_status.startup` / `link_status` report
  `initializing -> ready`, and device tools return an explicit
  "device link is still starting" error instead of an assert. All host
  `subprocess.run` calls now pin `stdin=DEVNULL`. Real-config measurement
  after the fix: `initialize` 0.42-0.51 s, `tools/list` 0.008 s.
  Guards: `mcp-client-smoke.py` 24 -> 26 (early-initialize + background
  boot checks), `mcp-degraded-probe.py` 10 -> 12 (static guards on the
  handshake path and stdin hygiene). No firmware change, no 28-tool
  contract change, adb still read-only.

- **MCP server no longer dies when the board is offline (2026-11-29)**:
  trusting `androidagent` in an MCP client while the ESP32 link was in
  Windows HOGP takeover produced `MCP error -32000: Connection closed`.
  `ResilientSession.start()` raised `CommandError` out of `daemon._amain()`
  before the stdio server could answer `initialize`. It now stays alive in
  a degraded state (`connected=false` plus the real cause), tool calls fail
  explicitly with "link down", and the background reconnect loop recovers
  the link automatically. Guarded by `scripts/mcp-degraded-probe.py`
  (10/10) and wired into pytest (21 -> 22). The MCP config now uses an
  absolute Python path because the system Python 3.12 lacks `bleak`.
  No firmware change, no 28-tool contract change, adb still read-only.

### Added

- **MCP client integration acceptance (2026-11-29)**: `scripts/mcp-client-smoke.py`
  launches `python -m host` as a real subprocess from an `mcpServers` config
  entry and drives the full MCP stdio handshake (initialize -> initialized ->
  tools/list -> tools/call) over UTF-8 byte pipes with JSON-RPC id matching.
  `androidagent` registered in `~/.workbuddy/mcp.json`. Offline 24/24,
  real-device `--live-loop` 21/21 (ble + adb). Two MCP-entry gaps found:
  stable-frame evidence is not exposed by `screenshot`, and the first
  screenshot during scrcpy warm-up always falls back to `screencap`.
  No firmware change, no 28-tool contract change, adb still read-only.
- **L1-L4 orchestration architecture (2026-11-29, host-side only, zero
  firmware / zero 28-tool contract change)**: born from the first real-device
  task "打开抖音搜索漂白", where the BLE link, calibration (2.86 px), 28 tools,
  observation TTL and auto-reconnect were all healthy but the host lacked an
  observe -> decide -> act -> assert loop.
  - **L1 `host/link_guard.py`**: serialises every CLI write (business commands
    AND keepalive pings) under one lock, probes only when genuinely idle,
    half-open retries a missed ping in-process and requires 3 consecutive
    failed rounds before declaring the link broken. Root cause of the old
    "link jitter" was a racy 3.0 s unconditional ping on the same GATT
    characteristic, not the WinRT environment. `link_worker.py` now reports
    guard state in its `status` event.
  - **L2 `host/screen_source.py` + `host/ui_hierarchy.py`**: scrcpy is now a
    *stream* (fingerprint ring); `capture_stable()` waits for N consecutive
    low-delta frames and honestly flags `stable=false` on timeout/fallback.
    Read-only `uiautomator dump` + `dumpsys window` supply exact physical-pixel
    bounds and `mCurrentFocus`, so coordinates are never eyeballed.
  - **L3 `host/device_session.py`**: one closed loop -- refresh observation
    immediately before the action, resolve selector -> bounds, dispatch,
    settle, assert on UI evidence, and `tool_retry()` on link drops.
  - **L4 `host/task_runner.py`**: goal-driven in-process orchestrator
    (`python -m host.task_runner --goal/--plan/--interactive`), deliberately
    NOT a new MCP tool. `done_when` skips satisfied fallbacks. Interactive
    mode is a single-line JSON step stream with no file bridge.
  - **UTF-8 on both stdio ends**: read side now uses `sys.stdin.buffer` +
    explicit UTF-8 decode in daemon / task_runner / link_worker; a cp1252
    locale used to mangle Chinese UI selectors into `target=None`.
  - `docs/task-plan-douyin.json` example plan; `device_status` advertises the
    four layers. Guard `scripts/l1l4-probe.py` (45/45, includes a mock
    end-to-end goal run); pytest adapter 18 -> 20 (normal + cp1252).

- **D-0 platform declarations + distribution docs**: `pyproject.toml` gains the
  macOS classifier; `.github/workflows/ci.yml` adds `macos-latest` x Py 3.12
  (offline suite only -- real-device BLE dual-central on macOS is still
  experimental); new `docs/QUICKSTART.md` covers install-from-scratch, the
  three untracked external binaries, pairing, per-platform serial names and an
  explicit support matrix.
- **D-1 platform guard**: `scripts/d-platform-probe.py` (42/42) asserts all
  four adb-resolution branches, three-platform ffmpeg / adb / serial / BLE
  hints, the unchanged E9 classifier, the platform declarations and the
  evidence hygiene; wired into the pytest adapter (17 -> 18).
- **P0-1 engineering base**: `pyproject.toml` (`requires-python>=3.10`, pinned
  upper bounds, `dev` extra), root `LICENSE` / `NOTICE` (MIT + Henry Yuan
  upstream attribution), `CHANGELOG.md`, first tag `v0.2.0`.
- `tests/test_probes.py`: a pytest adapter that runs every standalone offline
  probe in an isolated `ANDROID_AGENT_HOME`; ruff lint config and
  `.github/workflows/ci.yml` (Ubuntu/Windows x Py 3.10/3.12, lint + regression).
- **C group**: `scripts/setup-tools.py` (verify / optionally download adb,
  scrcpy-server and ffmpeg; `ffmpeg -version` validation) and
  `scripts/doctor.py` (one-shot read-only diagnosis of adb, HID Mouse+Keyboard,
  HOGP bond, resolution, wakefulness, pair keys; opt-in CP210x serial and BLE
  scan probes, never injects input).
- **P0-2 observation contract**: `host/observations.py` binds every input
  action to the exact screenshot it was decided on. `screenshot` now returns
  `observationId` / `frameTime` / `observationTtlSeconds` /
  `observationStrict`; all 12 input tools accept an optional `observation_id`
  and reject unknown, expired (>60 s), consumed, superseded or
  resolution-changed observations BEFORE any BLE HID report is sent. A
  successful action consumes the observation (forcing observe -> one action ->
  observe); a failed action does not. Strict mode is opt-in
  (`ANDROID_AGENT_OBSERVATION_STRICT=1`) so the 26 tools, `intent_run` replay
  and all existing smoke scripts stay compatible by default. `build_request`
  records the id in history. Offline guard: `scripts/p0-observation-probe.py`
  (38/38), added to the pytest adapter.
- **P0-3 capability negotiation + emergency stop**: two new LOCAL tools,
  bringing the surface to **28 tools (14 device + 14 local)**.
  - `device_status`: protocol/server versions, transport, link / video /
    observation state, calibration + screen snapshot, and a `capabilities`
    block (allowed actions, buttons, keys, modifiers, scroll / stroke / text /
    intent limits, `emergencyStop`). Sends no board command and touches no adb.
    `host/capabilities.py` mirrors the firmware `kKeyNames[]` / `pressCombo()`
    tables; `scripts/p0-status-probe.py` statically asserts they still match.
  - `stop`: invalidates every observation and sends firmware `reset`
    (`ble_hid_release_all()` + `holdUntil = 0`) to release held HID
    keys/buttons and cancel a timed press. Emits NO input event, keeps the BLE
    link up (P0-8 already covers a real link drop), and reports what it did.
  - Tool-count assertions across `p1` / `p1b` / `p1c` / `e6` / `g-stroke`
    updated 26 -> 28; `p0-observation-probe.py` now compares against the
    explicit tool sets instead of a hard-coded count.
- Offline guards: `scripts/p0-observation-probe.py` (38/38) and
  `scripts/p0-status-probe.py` (40/40), both wired into the pytest adapter;
  `ruff check .` and `pytest -q` (14/14) pass. No firmware change / re-flash.
- Real-device check (`ble`, no re-flash): daemon `ready transport=ble
  tools=28`, `device_status` `connected=true` / `toolCount=28`, `stop` sent
  firmware `reset` and got a reply (`released=true`, `error=null`, link kept),
  `observation.activeCount=0` afterwards. `doctor.py --serial COM7` returned
  `1 info => ok`. The phone's adb was offline (USB unplugged, wireless
  refused), so e6 / g-stroke smoke was not re-run; E9 GATT discovery hit the
  known WinRT timeout and produced its Chinese advice.

### Changed

- **D-1 platform-neutral tool paths + platform-aware diagnostics**:
  - `host/config.py`: `ADB` is resolved by `resolve_adb()` (explicit override >
    project-local `adb[.exe]` for this OS > `shutil.which("adb")` > the old
    diagnostic path) instead of a hard-coded `adb.exe`. This was the macOS
    blocker: `ScrcpySession.start()` and `FrameSource` only check
    `Path(adb).is_file()`, so a brew / darwin adb left the runtime with no
    frames at all (including the screencap fallback). Windows behaviour is
    byte-identical (verified against the existing `adb.exe`).
  - `scripts/setup-tools.py`: `ffmpeg_hint()` / `adb_hint()` give brew / apt /
    gyan.dev advice per platform. `host/hogp_guard.py`: `platform_remedy()`
    gives CoreBluetooth (TCC permission, Terminal.app, UUID addresses) / BlueZ
    instructions while the pure `diagnose()` classifier and `REMEDY` stay
    unchanged. `scripts/doctor.py`: serial examples and BLE hints are
    platform-aware and injectable.
  - Evidence hygiene: absolute local paths in `docs/p0-6-wake*.json` are now
    repository-relative (JSON still parses); the private wireless-adb LAN
    address in `docs/regression-2026-11-28.md` is redacted.
  - `AGENTS.md` / README / host README / `docs/daemon-protocol.md` updated:
    support matrix, 18/18 pytest, 42/42 guard, `AGENT_HOME` defaults aligned
    with `config.agent_home()`.
- **Architecture S-level (host-side only, zero contract change)**:
  - S-1: `Runtime.call`'s 5 special short-circuits, 14-branch `if/elif` chain
    and the `_local_call` dispatcher are replaced by a single `HANDLERS`
    registry (`ToolHandler`: `fn` / `kind` / `binds` / `content`).
    `DEVICE_TOOLS`, `LOCAL_TOOLS`, `INPUT_TOOLS`, `ASYNC_LOCAL_TOOLS` and the
    `observation_id` schema injection are now DERIVED from `HANDLERS`, so
    adding a tool takes exactly two edits (`TOOLS` + `HANDLERS`). All four
    public sets keep their exact previous values; the 28-tool surface,
    observation validation / consumption, history and `intent_run` replay
    semantics are unchanged.
  - S-2: `screenshot`'s text+image content shaping moved to
    `format_tool_content()`; `MCPServer.handle` no longer names a business tool.
    Output bytes are identical.
  - S-3: new root `AGENTS.md` moves the hard-won operational rules (CP210x
    DTR/RTS, `unpair-cli` vs `unpair`, plain-channel newline, Windows LF line
    endings, per-edge strokes, WinRT cold start / HOGP takeover, MCP stdio
    UTF-8 on both ends, scrcpy / calibration constants) out of chat memory
    into the repository.
  - New offline guard `scripts/s-handlers-probe.py` (38/38): registry
    completeness, derived sets, schema injection, static assertions that the
    protocol layer is decoupled, pure `format_tool_content` tests, and a live
    dispatch of all 28 tools through the mock daemon. Wired into the pytest
    adapter (16 -> 17). `ruff check .` clean, `pytest -q` 17/17 in both normal
    and cp1252 locales. No firmware change / re-flash.

### Fixed

- **MCP stdio is explicitly UTF-8 on both ends** (the first real CI run exposed
  a Windows-only cp1252 failure):
  - Write side: `host/daemon.py` now writes UTF-8 bytes via `_write_utf8()`
    instead of relying on the process locale. A `json.dumps(ensure_ascii=False)`
    reply containing Chinese (E8 calibration hints in `device_info`) raised
    `UnicodeEncodeError` and killed the whole stdio round trip.
  - Read side: every client that starts `python -m host` (the `p1` / `p1b` /
    `p1-smoke` probes and the `e6` / `e7` / `g-stroke` / `p1-reconnect` smoke
    drivers) now passes `encoding="utf-8"`. With `text=True` and no encoding,
    the OS locale (cp1252 on GitHub Actions `windows-latest`) tried to decode
    UTF-8 Chinese, raised `UnicodeDecodeError` inside the reader thread and
    left `stdout=None` — so `p1` reported 59/60 and `g-stroke-mock` 5/6.
  - Two pytest guards: one pins `PYTHONIOENCODING=cp1252` on every OS, the other
    statically asserts every daemon client decodes UTF-8. CI deliberately does
    NOT set `PYTHONIOENCODING`, so Windows keeps acting as a hostile-encoding
    regression environment. `ruff check .`, `pytest -q` (16/16) and the full
    suite under cp1252 all pass. No firmware change / re-flash.

## [0.2.0] - 2026-11-29

The first tagged release. Everything below was verified on real hardware
(ESP32-WROOM-32E, PHY110 / ColorOS 16, 1080x2376) plus a fully offline
regression suite. The functional baseline is commit `f8d8854`; the local tag
`v0.2.0` is placed on the P0-1 engineering-base commit that added the licence,
packaging and CI files (the repository was published to GitHub afterwards).

### Added

- **Encrypted CLI + dual central**: X25519 -> HKDF-SHA256 -> AES-128-GCM over
  NimBLE vendor service `...0010`; Android HOGP and the computer-side CLI stay
  connected at the same time. 180 s PAIR window, long-lived keys in
  `%APPDATA%\androidagent` (never in the repository).
- **Pure-Python MCP daemon** (`python -m host`, JSON-RPC 2.0 over stdio):
  26 tools -- 14 device + 12 local -- with `ble` / `plain` / `mock` transports.
- **Low-latency frames**: scrcpy v3.3.1 `raw_stream=true` bare Annex-B H.264 +
  static ffmpeg, newest-frame memory read (0.0 ms vs 539 ms `screencap`),
  `adb screencap` fallback, `video_status` with resolution-mismatch hints.
- **Chinese / Unicode input**: scrcpy `SET_CLIPBOARD` (data only) + BLE HID
  `Ctrl+V`; `paste_text` supports long text, multi-line text and emoji.
  `type_text` stays strictly ASCII-only.
- **Automatic reconnect**: fresh-process worker after a link drop, exponential
  backoff with a 5 s WinRT ACL-release floor, no replay of interrupted commands
  (P0-8 safety), `link_status` policy surface.
- **Intent write side**: `intent_save/show/list/delete/run/export/import`,
  0-1000 screen-unit recipes, dry-run, step caps, secret refusal.
- **Dual-axis scroll + continuous strokes**: `scroll` Wheel lines + AC Pan,
  host-side `path` (2-20 points) and `circle` (8-48 segments) discretised into
  `press + N atomic move + release`, integer HID endpoints, report budget.
- **Diagnostics**: E7 link-stress, E8 calibration drift / device-change health,
  E9 Windows HOGP-takeover detection with actionable Chinese advice.
- **Firmware safety**: P0-8 per-`conn_handle` CCCD accounting and CLI-only
  disconnect handling; P0-9 strict `strtol`, control-character rejection,
  `MOVE_MAX_UNITS` / `MOVE_MAX_REPORTS` / `CLI_PLAIN_CAP` budgets.
- **Toolchain upgrade**: espressif32 8.0.0 / Arduino core 3.3.12 / IDF 5.5 /
  GCC 14.2 / NimBLE-Arduino 2.6.0, `LongPathsEnabled=1`, zero compiler warnings.

### Fixed

- `unpair` split into `unpair-cli` (CLI pairing only, preserves the Android
  HOGP bond) and full `unpair` (also `deleteAllBonds()`); `p0-7-cli.py` uses the
  bond-preserving variant so no manual re-pairing is needed.
- Plain GATT channel: removed the trailing `\n` in `PlainSession._send()` that
  P0-9's control-character guard silently rejected; firmware now strips at most
  one trailing CR/LF and logs rejections.
- NimBLE 2.x advertising race: `ble_poll()` idempotently restarts advertising
  every second while a central slot is free (Android connecting used to stop it
  forever).
- Windows HOGP takeover: `BluetoothCacheMode.UNCACHED` on WinRT plus E9
  diagnosis when the OS exposes only cached standard HID services.

### Verification

Offline: `p1 61/61`, `p1b 73/73`, `p1c 56/56`, `p0-89 81/81`,
`e-probe 84/84`, `g-probe 130/130`, `e9 --offline 11/11`,
`g-stroke-smoke --transport mock 25/25`, upstream crypto vectors `20/20`.
Real hardware: `p1-smoke PASS`, `p1-reconnect-smoke 10/10` (ble + plain),
`scrcpy-smoke 22/22`, `e6-tools-smoke 56/56`, `e7-link-stress 32/32`,
`e9` GATT 20 items complete, `calibration_health` baseline PHY110,
`g-stroke-smoke --transport ble 29/29`, smiley drawn with `path` + `circle`.

## [0.1.0] - 2026-11-27

Initial ESP32-WROOM-32E Android AI Agent: BLE HOGP mouse/keyboard, serial and
BLE command DSL, `adb screencap` frames, pointer calibration
(`pixelsPerHidUnit=2.03973`, R2=0.999986), P0 hardware evidence in `docs/`.

<!-- No git remote is configured yet; tags v0.1.0 / v0.2.0 are local only.
     Add compare/release links here once the repository is published. -->
