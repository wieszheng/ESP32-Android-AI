/**
 * Minimal PNG encoder for the offline mock. Zero runtime dependencies: the
 * mock must be runnable before any ESP32 board, Android phone or ffmpeg exists.
 */

import { deflateSync } from 'node:zlib';
import type { DaemonRequest, DaemonResponse, ScreenshotData } from './protocol.js';

const W = 540;
const H = 1080;

interface MockState {
  step: number;
  hue: number;
  pointer: [number, number];
  lastAction: string;
  text: string;
}

const state: MockState = {
  step: 0,
  hue: 0,
  pointer: [W / 2, H / 2],
  lastAction: 'idle',
  text: '',
};

const CRC_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    table[n] = c >>> 0;
  }
  return table;
})();

function crc32(buf: Buffer): number {
  let c = 0xffffffff;
  for (const b of buf) c = (CRC_TABLE[(c ^ b) & 0xff] ?? 0) ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

function chunk(type: string, data: Buffer): Buffer {
  const len = Buffer.alloc(4);
  len.writeUInt32BE(data.length, 0);
  const body = Buffer.concat([Buffer.from(type, 'ascii'), data]);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(body), 0);
  return Buffer.concat([len, body, crc]);
}

type RGB = [number, number, number];

function encodePng(width: number, height: number, paint: (x: number, y: number) => RGB): Buffer {
  const raw = Buffer.alloc((width * 4 + 1) * height);
  for (let y = 0; y < height; y++) {
    const row = y * (width * 4 + 1);
    raw[row] = 0;
    for (let x = 0; x < width; x++) {
      const [r, g, b] = paint(x, y);
      const p = row + 1 + x * 4;
      raw[p] = r;
      raw[p + 1] = g;
      raw[p + 2] = b;
      raw[p + 3] = 255;
    }
  }
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8;
  ihdr[9] = 6;
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', ihdr),
    chunk('IDAT', deflateSync(raw)),
    chunk('IEND', Buffer.alloc(0)),
  ]);
}

/** A fake Android screen: status bar, app bar, cards, nav bar and the HID pointer. */
function paint(x: number, y: number): RGB {
  if (y < 44) return [32, 33, 36];
  if (y < 120) return [24, 110, 190];
  if (y > H - 90) return [238, 238, 240];
  if (y > 140 && (y - 140) % 160 < 130 && x > 24 && x < W - 24) {
    const card = Math.floor((y - 140) / 160);
    const shift = (state.hue + card * 37) % 110;
    return [232 - Math.floor(shift / 3), 238 - Math.floor(shift / 6), 248 - Math.floor(shift / 8)];
  }
  const dx = x - state.pointer[0];
  const dy = y - state.pointer[1];
  if (dx * dx + dy * dy < 64) return [18, 18, 20];
  return [250, 250, 252];
}

/**
 * Answers one daemon.Request without hardware. Only actions mutate the screen,
 * so two screenshots in a row are identical — that is what "settled" means.
 */
export function mockCall(req: DaemonRequest): DaemonResponse {
  switch (req.cmd) {
    case 'screenshot': {
      const png = encodePng(W, H, paint);
      const data: ScreenshotData = { format: 'png', data: png.toString('base64'), width: W, height: H };
      return { status: 'ok', data };
    }
    case 'version':
      return { status: 'ok', data: { version: 'mock' } };
    case 'info':
      return {
        status: 'ok',
        data: {
          cmd: 'ok',
          hid: 'ok',
          video: 'mock',
          transport: 'mock',
          device: 'mock-esp32s3',
          last_action: state.lastAction,
          steps: state.step,
        },
      };
    case 'calibrate':
      state.step += 1;
      state.hue = (state.hue + 23) % 110;
      state.lastAction = 'calibrate';
      return { status: 'ok', data: { quality: 0.008, pixelsPerHidUnit: 2.5 } };
    case 'tap':
    case 'longpress':
    case 'swipe':
    case 'scroll': {
      state.step += 1;
      state.hue = (state.hue + 23) % 110;
      state.lastAction = req.cmd;
      const pts = req.pts ?? [];
      state.pointer = [pts[0] ?? W / 2, pts[1] ?? H / 2];
      return {
        status: 'ok',
        data: {
          changed: true,
          landed: [state.pointer[0], state.pointer[1]],
          step: state.step,
          note: 'mock: relative mouse homed, glided and clicked',
        },
      };
    }
    case 'text':
      state.step += 1;
      state.hue = (state.hue + 23) % 110;
      state.lastAction = 'text';
      state.text = req.text ?? '';
      return { status: 'ok', data: { changed: true, typed: state.text.length } };
    case 'keys':
    case 'button':
      state.step += 1;
      state.hue = (state.hue + 23) % 110;
      state.lastAction = req.cmd;
      return { status: 'ok', data: { changed: true } };
    case 'wake':
      state.step += 1;
      state.hue = (state.hue + 23) % 110;
      state.lastAction = 'wake';
      return { status: 'ok', data: { changed: true, woke: true, note: 'mock: net-zero REL_X +1/-1 poke' } };
    default:
      return { status: 'error', error: `mock: unknown cmd ${req.cmd}` };
  }
}
