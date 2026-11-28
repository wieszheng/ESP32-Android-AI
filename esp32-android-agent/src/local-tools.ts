/**
 * Local tools: run history, saved intents and long-term memory live in the
 * config dir on this computer, never on the phone. Mirrors the upstream
 * cli/internal/app/mcp_local.go idea, with a deliberately small file store.
 */

import { appendFileSync, existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import type { DaemonResponse } from './protocol.js';
import { configDir } from './protocol.js';

interface HistoryEntry {
  t: string;
  tool: string;
  args: Record<string, unknown>;
  ok: boolean;
}

interface Intent {
  name: string;
  prompt: string;
  hints: string[];
  steps: unknown[];
  updated: string;
}

function dir(): string {
  const d = configDir();
  mkdirSync(d, { recursive: true });
  return d;
}

function readJson<T>(name: string, fallback: T): T {
  const p = join(dir(), name);
  if (!existsSync(p)) return fallback;
  try {
    return JSON.parse(readFileSync(p, 'utf8')) as T;
  } catch {
    return fallback;
  }
}

function writeJson(name: string, value: unknown): void {
  writeFileSync(join(dir(), name), `${JSON.stringify(value, null, 2)}\n`, 'utf8');
}

/** Records a device-tool call so history_show can replay what happened. */
export function recordAction(tool: string, args: Record<string, unknown>, ok: boolean): void {
  const line = JSON.stringify({ t: new Date().toISOString(), tool, args, ok } satisfies HistoryEntry);
  try {
    appendFileSync(join(dir(), 'history.jsonl'), `${line}\n`, 'utf8');
  } catch {
    // local bookkeeping must never break a device action
  }
}

const SENSITIVE = /(password|passwd|密码|验证码|otp|\bcode\b|card|卡号|身份证|\b\d{6,}\b)/i;

function int(args: Record<string, unknown>, key: string, fallback: number): number {
  const v = Number(args[key]);
  return Number.isFinite(v) && v > 0 ? Math.floor(v) : fallback;
}

function str(args: Record<string, unknown>, key: string): string {
  const v = args[key];
  return typeof v === 'string' ? v : String(v ?? '');
}

export function callLocalTool(name: string, args: Record<string, unknown>): DaemonResponse {
  switch (name) {
    case 'history_show': {
      const p = join(dir(), 'history.jsonl');
      const lines = existsSync(p)
        ? readFileSync(p, 'utf8').split('\n').filter((l) => l.trim().length > 0)
        : [];
      const entries = lines.slice(-int(args, 'limit', 20)).reverse().map((l) => {
        try { return JSON.parse(l) as HistoryEntry; } catch { return { t: '', tool: 'unknown', args: {}, ok: false }; }
      });
      return { status: 'ok', data: { entries, total: lines.length } };
    }

    case 'intent_list': {
      const intents = readJson<Record<string, Intent>>('intents.json', {});
      return {
        status: 'ok',
        data: Object.values(intents).map((i) => ({ name: i.name, prompt: i.prompt, steps: i.steps.length, updated: i.updated })),
      };
    }

    case 'intent_show': {
      const key = str(args, 'name');
      const intents = readJson<Record<string, Intent>>('intents.json', {});
      const found = intents[key];
      if (!found) return { status: 'error', error: `no intent named ${key}` };
      return { status: 'ok', data: found };
    }

    case 'memory_recall': {
      const query = str(args, 'query').toLowerCase();
      const p = join(dir(), 'MEMORY.md');
      const lines = (existsSync(p) ? readFileSync(p, 'utf8') : '')
        .split('\n')
        .map((l) => l.replace(/^[-*]\s*/, '').trim())
        .filter((l) => l.length > 0 && !l.startsWith('#'));
      const words = query.split(/\s+/).filter((w) => w.length > 1);
      const scored = lines
        .map((text) => ({ text, score: words.reduce((n, w) => n + (text.toLowerCase().includes(w) ? 1 : 0), 0) }))
        .filter((e) => e.score > 0 || words.length === 0)
        .sort((a, b) => b.score - a.score)
        .slice(0, int(args, 'limit', 5));
      return { status: 'ok', data: { entries: scored.map((e) => e.text) } };
    }

    case 'memory_add': {
      const text = str(args, 'text').trim();
      if (!text) return { status: 'error', error: 'text is empty' };
      if (SENSITIVE.test(text)) {
        return { status: 'error', error: 'refusing to store passwords, codes, card or ID numbers' };
      }
      const kind = str(args, 'kind') || 'fact';
      const p = join(dir(), 'MEMORY.md');
      if (!existsSync(p)) writeFileSync(p, '# MEMORY\n\n', 'utf8');
      appendFileSync(p, `- [${kind}] ${text}\n`, 'utf8');
      return { status: 'ok', data: { stored: true, kind } };
    }

    default:
      return { status: 'error', error: `unknown local tool ${name}` };
  }
}
