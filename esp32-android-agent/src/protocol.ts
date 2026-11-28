/**
 * Wire contract shared with the Go daemon.
 *
 * Upstream reference: cli/internal/daemon/server.go (Request / Response) and
 * cli/internal/app/mcp.go (the MCP tool surface). One JSON request line in,
 * one JSON response line out, over a local socket. Nothing in here is iOS
 * specific — the same shape is used by the Android port.
 */

import { homedir } from 'node:os';
import { join } from 'node:path';

export type Transport =
  | { mode: 'tcp'; host: string; port: number }
  | { mode: 'unix'; path: string }
  | { mode: 'mock' };

/** Mirrors daemon.Request in Go. Field names are snake_case on the wire. */
export interface DaemonRequest {
  cmd: string;
  device?: string;
  /** screenshot pixel coordinates: [x,y] for tap, [x1,y1,x2,y2] for swipe */
  pts?: number[];
  text?: string;
  ms?: number;
  format?: string;
  quality?: number;
  scale?: number;
  max_size?: number;
  aim?: boolean;
  count?: number;
}

/** Mirrors daemon.Response in Go: {"status":"ok","data":...} or {"status":"error","error":"..."}. */
export interface DaemonResponse<T = unknown> {
  status: 'ok' | 'error';
  data?: T;
  error?: string;
}

export interface ScreenshotData {
  /** "png" or "jpeg" */
  format: string;
  /** base64, without the data: prefix */
  data: string;
  width: number;
  height: number;
}

export interface ToolSpec {
  name: string;
  description: string;
  inputSchema: {
    type: 'object';
    properties: Record<string, unknown>;
    required: string[];
  };
}

export const MCP_PROTOCOL_VERSION = '2025-06-18';
export const SERVER_INFO = { name: 'androidagent', version: '0.1.0' } as const;
export const INSTRUCTIONS = [
  'Drives a real Android phone through an ESP32-S3 BLE HID board.',
  'Loop: screenshot, decide ONE action, screenshot again; never chain taps blind.',
  'Coordinates for tap/swipe/longpress are pixels of the returned screenshot.',
  'Input is a hardware Bluetooth mouse+keyboard: all actions are real HID events, never adb injection.',
  'Screenshots come from scrcpy over ADB; FLAG_SECURE screens (banking, DRM) are black by design.',
].join(' ');

export const DEFAULT_TCP_HOST = '127.0.0.1';
export const DEFAULT_TCP_PORT = 27201;

export function transportFromEnv(): Transport {
  const mode = (process.env.ANDROID_AGENT_TRANSPORT ?? 'tcp').toLowerCase();
  if (mode === 'mock') return { mode: 'mock' };
  if (mode === 'unix') {
    const path = process.env.ANDROID_AGENT_SOCKET;
    if (!path) throw new Error('ANDROID_AGENT_SOCKET is required when ANDROID_AGENT_TRANSPORT=unix');
    return { mode: 'unix', path };
  }
  if (mode !== 'tcp') throw new Error(`unknown ANDROID_AGENT_TRANSPORT: ${mode}`);
  const port = Number(process.env.ANDROID_AGENT_PORT ?? DEFAULT_TCP_PORT);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error(`invalid ANDROID_AGENT_PORT: ${process.env.ANDROID_AGENT_PORT}`);
  }
  return { mode: 'tcp', host: process.env.ANDROID_AGENT_HOST ?? DEFAULT_TCP_HOST, port };
}

export function deviceFromEnv(): string | undefined {
  return process.env.ANDROID_AGENT_DEVICE || undefined;
}

/** Where history, intents and MEMORY.md live. Matches the upstream "config dir" idea. */
export function configDir(): string {
  const fromEnv = process.env.ANDROID_AGENT_HOME;
  if (fromEnv) return fromEnv;
  if (process.platform === 'win32') {
    return join(process.env.APPDATA ?? join(homedir(), 'AppData', 'Roaming'), 'androidagent');
  }
  if (process.platform === 'darwin') {
    return join(homedir(), 'Library', 'Application Support', 'androidagent');
  }
  return join(process.env.XDG_CONFIG_HOME ?? join(homedir(), '.config'), 'androidagent');
}
