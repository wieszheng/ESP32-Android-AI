#!/usr/bin/env node
/**
 * Offline MCP contract probe. Spawns dist/index.js in mock mode and drives a
 * full JSON-RPC conversation. Run after `npm install && npm run build`.
 */

import { spawn } from 'node:child_process';
import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(fileURLToPath(new URL('.', import.meta.url)), '..');
const entry = join(root, 'dist', 'index.js');
const home = mkdtempSync(join(tmpdir(), 'androidagent-probe-'));

const child = spawn(process.execPath, [entry], {
  env: { ...process.env, ANDROID_AGENT_TRANSPORT: 'mock', ANDROID_AGENT_HOME: home },
  stdio: ['pipe', 'pipe', 'pipe'],
});

child.stderr.on('data', (c) => process.stderr.write(`[server] ${c}`));

let buf = '';
let nextId = 0;
const pending = new Map();

child.stdout.on('data', (chunk) => {
  buf += chunk.toString('utf8');
  let i;
  while ((i = buf.indexOf('\n')) >= 0) {
    const line = buf.slice(0, i).trim();
    buf = buf.slice(i + 1);
    if (!line) continue;
    let msg;
    try { msg = JSON.parse(line); } catch { console.error('bad line:', line); continue; }
    const resolve = pending.get(msg.id);
    if (resolve) { pending.delete(msg.id); resolve(msg); }
  }
});

function request(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++nextId;
    pending.set(id, resolve);
    child.stdin.write(`${JSON.stringify({ jsonrpc: '2.0', id, method, params })}\n`);
    setTimeout(() => {
      if (pending.has(id)) { pending.delete(id); reject(new Error(`timeout: ${method}`)); }
    }, 15000);
  });
}

function assert(cond, msg) {
  if (!cond) throw new Error(`ASSERT FAILED: ${msg}`);
  console.log(`  ok  ${msg}`);
}

const PNG_MAGIC = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);

async function main() {
  console.log('== initialize ==');
  const init = await request('initialize', {
    protocolVersion: '2025-06-18',
    capabilities: {},
    clientInfo: { name: 'mcp-probe', version: '1.0.0' },
  });
  assert(init.result?.serverInfo?.name === 'androidagent', 'serverInfo.name = androidagent');
  assert(init.result?.protocolVersion === '2025-06-18', 'protocol version echoed');
  assert(typeof init.result?.instructions === 'string', 'instructions present');
  child.stdin.write(`${JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' })}\n`);

  console.log('== tools/list ==');
  const list = await request('tools/list', {});
  const tools = list.result?.tools ?? [];
  assert(Array.isArray(tools) && tools.length >= 15, `tools listed: ${tools.length}`);
  for (const required of ['screenshot', 'tap', 'swipe', 'press_button', 'calibrate', 'memory_add']) {
    assert(tools.some((t) => t.name === required), `tool ${required} defined`);
  }

  console.log('== screenshot ==');
  const shot = await request('tools/call', { name: 'screenshot', arguments: {} });
  const image = shot.result?.content?.find((c) => c.type === 'image');
  assert(!!image, 'image content returned');
  assert(image.mimeType === 'image/png', 'mimeType = image/png');
  const bytes = Buffer.from(image.data, 'base64');
  assert(bytes.subarray(0, 8).equals(PNG_MAGIC), `decodes to a valid PNG (${bytes.length} bytes)`);

  console.log('== device actions ==');
  const tap = await request('tools/call', { name: 'tap', arguments: { x: 120, y: 300, aim: true } });
  assert(tap.result?.isError === false, 'tap succeeded');
  assert(JSON.parse(tap.result.content[0].text).changed === true, 'tap reports changed: true');
  const info = await request('tools/call', { name: 'device_info', arguments: {} });
  assert(JSON.parse(info.result.content[0].text).hid === 'ok', 'device_info reports hid ok');
  const btn = await request('tools/call', { name: 'press_button', arguments: { button: 'BACK' } });
  assert(btn.result?.isError === false, 'press_button BACK accepted');

  console.log('== local tools ==');
  const add = await request('tools/call', {
    name: 'memory_add', arguments: { text: 'prefers dark mode in settings', kind: 'preference' },
  });
  assert(add.result?.isError === false, 'memory_add stored a line');
  const refused = await request('tools/call', {
    name: 'memory_add', arguments: { text: 'my password is 123456', kind: 'fact' },
  });
  assert(refused.result?.isError === true, 'memory_add refuses secrets');
  const recall = await request('tools/call', { name: 'memory_recall', arguments: { query: 'dark' } });
  assert(JSON.parse(recall.result.content[0].text).entries.length > 0, 'memory_recall finds it');
  const hist = await request('tools/call', { name: 'history_show', arguments: { limit: 5 } });
  assert(JSON.parse(hist.result.content[0].text).total >= 3, 'history recorded device actions');

  console.log('\nALL PROBES PASSED · MCP contract is usable offline.');
}

main()
  .catch((err) => { console.error(`\nPROBE FAILED: ${err.message}`); process.exitCode = 1; })
  .finally(() => child.kill());
