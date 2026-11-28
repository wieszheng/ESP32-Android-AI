/**
 * MCP tool surface. The first nine tools keep the esp32agent contract so an
 * existing Claude Code / Codex config and SKILL.md keep working unchanged.
 * Android-only tools are appended; local tools are served by this process and
 * never reach the Go daemon.
 */

import type { DaemonRequest, ToolSpec } from './protocol.js';

const num = { type: 'number' } as const;
const int = { type: 'integer' } as const;
const str = { type: 'string' } as const;

function schema(required: string[], properties: Record<string, unknown>): ToolSpec['inputSchema'] {
  properties['device'] = {
    type: 'string',
    description: 'board id; only needed when several boards are around',
  };
  return { type: 'object', properties, required };
}

export const TOOLS: ToolSpec[] = [
  {
    name: 'screenshot',
    description: "The Android screen now, after the last action has settled. Coordinates for every other tool are pixels of this image.",
    inputSchema: schema([], {}),
  },
  {
    name: 'tap',
    description: 'Tap at x, y. Uses a relative HID mouse: the daemon homes the pointer, glides slowly to the target and clicks.',
    inputSchema: schema(['x', 'y'], {
      x: num,
      y: num,
      count: { ...int, description: 'taps in a row at the point; 2 is a double tap (default 1)' },
      aim: { type: 'boolean', description: 'locate and correct the pointer before clicking; use for small targets' },
    }),
  },
  {
    name: 'longpress',
    description: 'Press and hold at x, y (opens context menus, selects a word).',
    inputSchema: schema(['x', 'y'], {
      x: num,
      y: num,
      duration_ms: { ...int, description: 'hold duration in ms (default 1000)' },
    }),
  },
  {
    name: 'swipe',
    description: 'Drag from x1,y1 to x2,y2. Paced HID moves; Android has no momentum so content stops where the finger stops.',
    inputSchema: schema(['x1', 'y1', 'x2', 'y2'], { x1: num, y1: num, x2: num, y2: num }),
  },
  {
    name: 'type_text',
    description: 'Type into the focused field. BLE HID keyboard is ASCII only; Chinese pinyin candidates are a P4 item.',
    inputSchema: schema(['text'], { text: str }),
  },
  {
    name: 'press_key',
    description: 'Press a key or combo: enter, esc, tab, backspace, space, up, down, left, right, ctrl+a, ctrl+space ...',
    inputSchema: schema(['key'], { key: str }),
  },
  {
    name: 'press_button',
    description: 'Android system button. HOME/BACK use Consumer Control HID; RECENTS (APP_SWITCH is an alias) is Keyboard Alt+Tab - Android has no standard HID Recent Apps usage. Verified on ColorOS 16 / Android 16. Never substitute key esc (KEY_ESC = CLOSE_ALL_DIALOGS) or menu (KEY_COMPOSE) for BACK/RECENTS.',
    inputSchema: schema(['button'], {
      button: { type: 'string', enum: ['HOME', 'BACK', 'RECENTS', 'APP_SWITCH'] },
    }),
  },
  {
    name: 'scroll',
    description: 'Mouse wheel at x, y. Positive amount scrolls down. Native on Android, no gesture emulation needed.',
    inputSchema: schema(['x', 'y', 'amount'], { x: num, y: num, amount: int }),
  },
  {
    name: 'device_info',
    description: 'Link health: cmd (encrypted BLE command channel), hid (Android Bluetooth HID pairing), video (scrcpy), pointer calibration quality.',
    inputSchema: schema([], {}),
  },
  {
    name: 'calibrate',
    description: 'Re-measure pixels-per-HID-unit for this phone. Run after pairing, rotation, or when taps drift.',
    inputSchema: schema([], {}),
  },
  {
    name: 'wake',
    description: 'Light up a sleeping/off Android screen. Sends a net-zero HID mouse poke (REL_X +1 then -1): no click, no navigation, pointer stays put, ~235 ms to lit on ColorOS 16 / Android 16. Use when the screenshot is black or AOD-only. Never wake with volume keys - AOSP does not treat them as wake keys.',
    inputSchema: schema([], {}),
  },
  {
    name: 'history_show',
    description: 'Recent actions of this run, newest first. Local tool: no phone traffic.',
    inputSchema: schema([], { limit: { ...int, description: 'max entries (default 20)' } }),
  },
  {
    name: 'intent_list',
    description: 'Saved intents (replayable task recipes). Local tool.',
    inputSchema: schema([], {}),
  },
  {
    name: 'intent_show',
    description: 'One saved intent: prompt, hints and recorded steps with 0-1000 reference coordinates. Local tool.',
    inputSchema: schema(['name'], { name: str }),
  },
  {
    name: 'memory_recall',
    description: 'User preferences and app facts most related to the query. Local tool: reads MEMORY.md.',
    inputSchema: schema(['query'], { query: str, limit: { ...int, description: 'max entries (default 5)' } }),
  },
  {
    name: 'memory_add',
    description: 'Remember one line in the user words. Refuses passwords, codes and card/ID numbers. Local tool.',
    inputSchema: schema(['text'], { text: str, kind: { type: 'string', enum: ['preference', 'fact', 'app'] } }),
  },
];

/** Tools answered by this process, not forwarded to the Go daemon. */
export const LOCAL_TOOLS = new Set([
  'history_show',
  'intent_list',
  'intent_show',
  'memory_recall',
  'memory_add',
]);

function n(args: Record<string, unknown>, key: string): number {
  const v = args[key];
  return typeof v === 'number' ? v : Number(v ?? 0);
}

function s(args: Record<string, unknown>, key: string): string {
  const v = args[key];
  return typeof v === 'string' ? v : String(v ?? '');
}

/**
 * MCP tool call -> one daemon.Request.
 *
 * Commands marked [daemon ext] are not in the upstream Go daemon yet; see
 * daemon/PORTING.md for the small switch branches to add. Everything else
 * maps 1:1 to the existing mobilecli-style commands.
 */
export function toolToRequest(name: string, args: Record<string, unknown>, device?: string): DaemonRequest {
  const req: DaemonRequest = { cmd: name };
  if (device) req.device = device;
  switch (name) {
    case 'screenshot':
      req.cmd = 'screenshot';
      req.format = 'png';
      break;
    case 'tap':
    case 'longpress':
      req.cmd = name;
      req.pts = [n(args, 'x'), n(args, 'y')];
      if (name === 'tap') {
        if (args['count'] !== undefined) req.count = n(args, 'count');
        if (args['aim'] === true) req.aim = true;
      } else if (args['duration_ms'] !== undefined) {
        req.ms = n(args, 'duration_ms');
      }
      break;
    case 'swipe':
      req.cmd = 'swipe';
      req.pts = [n(args, 'x1'), n(args, 'y1'), n(args, 'x2'), n(args, 'y2')];
      break;
    case 'type_text':
      req.cmd = 'text';
      req.text = s(args, 'text');
      break;
    case 'press_key':
      req.cmd = 'keys';
      req.text = s(args, 'key');
      break;
    case 'press_button':
      req.cmd = 'button';
      req.text = s(args, 'button');
      break;
    case 'scroll': // [daemon ext]
      req.cmd = 'scroll';
      req.pts = [n(args, 'x'), n(args, 'y')];
      req.text = String(n(args, 'amount'));
      break;
    case 'device_info':
      req.cmd = 'info';
      break;
    case 'calibrate':
      req.cmd = 'calibrate';
      break;
    case 'wake': // [daemon ext]
      req.cmd = 'wake';
      break;
    default:
      throw new Error(`unknown tool ${name}`);
  }
  return req;
}
