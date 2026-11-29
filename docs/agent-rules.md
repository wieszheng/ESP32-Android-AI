---
name: androidagent
description: See and drive a real Android phone through an ESP32 BLE HID board (Bluetooth mouse + keyboard, screenshots on demand via ADB screencap). Use when asked to look at, tap, type on, or operate the Android device, or to test an Android app on a real phone.
---

# androidagent

`androidagent` is an MCP server on this computer. A small ESP32 board is a **real Bluetooth mouse and keyboard** paired with the Android phone; screenshots are captured on demand with `adb exec-out screencap -p` and returned only once the UI has settled. Every action is a hardware HID event — nothing is injected with `adb shell input`. There is no ffmpeg and no permanent video stream.

Every command returns JSON. There are 28 MCP tools:

- **Device (14)**: `screenshot`, `tap`, `longpress`, `swipe`, `type_text`, `paste_text`, `press_key`, `press_button`, `scroll`, `path`, `circle`, `device_info`, `calibrate`, `wake`.
- **Local (14)**: `history_show`, `intent_list`, `intent_show`, `intent_save`, `intent_delete`, `intent_run`, `intent_export`, `intent_import`, `device_status`, `stop`, `link_status`, `video_status`, `memory_recall`, `memory_add`.

## The loop

1. `screenshot` — returns the image **and an `observationId`** (plus frame time / TTL) **and stable-frame evidence**: `stable`, `stabilityReason`, `meanFrameDelta`, `frameSamples`, `settledSeconds`, `captureMode`. It captures a short on-demand burst of `screencap` frames and returns the last one only once consecutive 64px grey fingerprints stop changing. **If `stable=false` or a `STALE` warning is present, do NOT act on that frame — wait and screenshot again.** The same rule is embedded in `initialize.instructions`. **If the image is black / AOD-only, the screen is off: call `wake` first, wait ~300 ms, then screenshot again.**
2. Decide **one** action from what you see.
3. Act with `observation_id: <the last observationId>`. The daemon checks the binding **before any HID report leaves the host** and refuses an id that is unknown, older than 60 s, already consumed by a previous input, superseded by a newer screenshot, or taken at a different display resolution. A successful action consumes it, forcing a fresh screenshot before the next one; a failed action does not (retry with the same id is safe). Strict mode (`ANDROID_AGENT_OBSERVATION_STRICT=1`) makes the id mandatory; lenient mode keeps no-id calls working for compatibility, but you should still pass it. Coordinates are **pixels of that image**:
   - `tap x y` (add `aim: true` for small targets after a miss; `count: 2` double-taps)
   - `longpress x y duration_ms 1500`
   - `swipe x1 y1 x2 y2` (scroll a list: swipe up from lower to upper middle)
   - `type_text "hello"` (ASCII only), `paste_text "中文 / Unicode"` (clipboard data + BLE HID Ctrl+V), `press_key "enter"`, `press_key "ctrl+a"`
   - `press_button HOME | BACK | RECENTS | APP_SWITCH` — HOME/BACK 走 Consumer Control，RECENTS 走键盘 Alt+Tab（无标准 HID usage，ColorOS 16 已实测）；不要拿 `press_key esc` 当返回键（ESC 只会关闭对话框）
   - `scroll x y amount [pan]` — `amount` = vertical wheel lines, `pan` = horizontal AC Pan (both -127..127, positive = down / right)
   - `path points:[[x,y], ...]` (2-20 points, one continuous held-button stroke), `circle x y r [segments]` (default 36) — for drawing / signatures / gestures that need a continuous stroke rather than discrete taps; accuracy depends on the formal calibration `k=2.038`
   - `wake` — 点亮熄屏的手机（`REL_X +1/-1` 净零位移，不点击、不导航、指针不移动）
4. `screenshot` again and check the result before the next step. **Never chain several taps blind.**

If a tap returns `changed: false` or a `landed` coordinate that differs from the target, re-aim on the next step — the pointer is a *relative* HID mouse and the daemon reports where it actually landed.

## Typing

- The BLE HID keyboard sends **printable ASCII only**, one key per character: use `type_text`.
- **Chinese / Unicode is implemented**: use `paste_text`. It writes the text to the phone clipboard over the scrcpy **control-only** channel (`SET_CLIPBOARD`, `paste=0` — data only, no input event), then presses `Ctrl+V` via the real BLE HID keyboard. adb/scrcpy never injects a tap or key. `video_status` now reports the control socket + clipboard writes (no ffmpeg, no decoded frames); in mock mode `paste_text` reports `mock: true`.
- `paste_text` rejects control characters and oversized text; it does **not** clear the field. Tap the field first so it has focus, then `press_key ctrl+a` + `press_key backspace` to clear it.
- A hardware keyboard may hide the on-screen keyboard; the field still receives the keys.
- Never paste passwords or one-time codes into `memory_add`; the tool refuses them.

## Before a task

- **`device_status.startup.ready`** — the MCP handshake answers immediately
  while the BLE link and control-only clipboard channel initialize in the
  background. If it is `false`, poll `link_status` rather than sleeping a
  fixed number of seconds. Device tools return a clear `device link is still
  starting` error until hardware is ready; local tools always work.
  **`link_status` now reports `phase` (initializing/connecting/ready/
  recovering/down), `recoveryActive`, `recoveryAttempts`, `nextRetryS` and a
  machine-readable `diagnosis` (`code`, `action`, `hint`). The MCP connection
  stays usable while the board is offline — recovery keeps retrying in the
  background forever, so follow `diagnosis.action` instead of restarting or
  re-trusting the server.**
- `device_status` — one read-only call that negotiates capabilities (allowed actions / keys / buttons / scroll / stroke / text limits), reports transport, link, video, observation mode, calibration and screen size. Prefer it over guessing what the board supports; it sends no command to the board.
- `memory_recall` with the task words: the user's preferences and app facts.
- `device_info`: `cmd` and `hid` must be healthy; `video` is now a capture-mode string (`on-demand-stable-screencap`), not a live-stream flag. If `hid` is not `paired`, ask the user to pair the board in Android Bluetooth settings within the 3-minute window after power-on.
- `link_status` / `video_status`: quick health of the BLE worker (phase + diagnosis + background recovery) and the on-demand capture / control-only clipboard channel (no ffmpeg). If `link_status` shows `phase=recovering`, still proceed with local tools — the daemon recovers by starting a fresh worker process in the background and never blocks a tool call on the WinRT cooldown.
- If the screen is off (black/AOD screenshot), call `wake` once before doing anything else. **Do not try to wake with volume keys** — Android does not treat them as wake keys (measured on ColorOS 16 / Android 16).

## Emergency stop

Call `stop` (optional `reason`) when the Agent is going down the wrong path,
a stroke is stuck with the button held, or a human needs to take over. It
invalidates every `observationId` immediately (so no stale frame can be acted
on) and sends firmware `reset`, which releases all held HID keys/buttons and
cancels a timed `press_for` **without injecting any input event**. The BLE link
stays up so you can resume; check `hidRelease.error` if the link was already
down (P0-8 releases HID state on disconnect anyway). Always take a fresh
`screenshot` afterwards.

## Save what worked

1. `history_show` — the run's recorded actions.
2. `intent_list` / `intent_show` / `intent_save` — saved task recipes; steps use 0-1000 screen units, convert to pixels with `x * width / 1000`. `intent_save` validates steps at save time (action whitelist, coordinates, control characters, length). Steps may also be `path` (2-20 `[x,y]` unit pairs), `circle` (`x y r segments`) or `scroll` with `pan`; a circle's `r` is in X units on both axes so it stays round.
3. `intent_run` replays a recipe; `intent_export` / `intent_import` move recipes between machines. Follow recorded steps as references, not blindly: screenshot after each and compare. On a mismatch, drop the script and continue with the normal loop.

## Errors to act on

- `daemon unreachable` — start `python -m host` (the MCP server), or set `ANDROID_AGENT_TRANSPORT=mock` for an offline contract check.
- `hid not paired` — replug the board's power and pair in Android Bluetooth settings within 3 minutes.
- `command NOT replayed -- retry` — the BLE link dropped mid-command. The daemon already started a fresh worker, but deliberately did **not** resend the command (it cannot know whether the board executed it, and a blind replay could double-tap). Take a fresh `screenshot` before deciding to retry.
- **`link down ... [code] ... 处理：<action>`** — every tool error now carries a machine-readable `diagnosis` content part and `link_status` reports the same. Follow `diagnosis.action` instead of retrying blindly:
  - `hogp_takeover` → ask the human to **"忘记/忽略 ESP32 Agent 948C"** in Windows Bluetooth settings; the background loop reconnects automatically once it re-advertises.
  - `board_offline` / `worker_cold_start` / `acl_cooldown` → just wait; recovery is **forever** in the background, does not block any tool call, and needs no server restart / re-Trust.
  - `not_paired` → re-power the board and `pair` within the 3-minute window.
  - `adb_offline` → check `adb devices` / USB debugging / screen on (screenshots and UI bounds depend on it, independent of the BLE link).
- `screencap failed` — check `adb devices`, USB/Wi-Fi debugging and that the screen is on. There is no video decoder to fall back to; on-demand `screencap -p` is the ONLY frame source.
- `pointer drift` — call `calibrate`, then re-aim.
- `observation ... is consumed / superseded / expired / unknown / resolution changed` — the frame you acted on is no longer valid. Take a **new** `screenshot`, re-read the screen, then act with its fresh `observationId`. Do not reuse an id from an earlier turn.

## Limits

- **FLAG_SECURE screens are black** (banking, payment, DRM video). This is an Android GPU-level restriction; no non-root workaround. Do not keep retrying — tell the user.
- No adb injection is used for actions, by design. No app install/launch, no power button. A **data-only clipboard bridge** exists (`paste_text` writes clipboard bytes via the scrcpy control-only channel; the paste key still comes from BLE HID). VOLUP/VOLDN exist via `press_button` but **are not wake keys** (measured on ColorOS 16); use `wake` to light a sleeping screen.
- Screenshots come over ADB: USB debugging (or Wi-Fi ADB) must be on. **There is no ffmpeg and no always-on video stream**: each `screenshot` takes a short burst of `adb exec-out screencap -p` (~0.5 s per frame on USB, several seconds on a slow Wi-Fi ADB link, run off the event loop) until the UI settles, so a screenshot costs a few seconds instead of being a 0 ms memory read. A verdict always rests on at least `STABLE_FRAME_COUNT=3` captured frames — the 4 s soft timeout never cuts in before that, so a slow link cannot produce a bogus `stable=false`. `max_size=0` / physical 1080×2376 pixels are preserved — never scale, or tap coordinates will silently mis-aim.
- Coordinates are approximate until calibration has learned this phone's mouse acceleration curve. Prefer `aim: true` on small targets.
- `path` / `circle` are **relative-mouse strokes**, not absolute touch: they hold the left button and walk a polyline of atomic `move` reports. Max 20 points / 48 circle segments per stroke; points outside the screen are clamped to the edge; a stroke longer than 64 move commands or 6000 HID reports is refused (not truncated). A dropped BLE link releases the held button on the board (P0-8).
