/**
 * MCP server over stdio, hand-written JSON-RPC 2.0 (same shape as upstream
 * cli/internal/app/mcp.go). Zero runtime dependencies, so the OpenX Electron
 * main process can spawn it directly.
 *
 * IMPORTANT: stdout carries JSON-RPC only. All diagnostics go to stderr.
 */

import readline from 'node:readline';
import type { DaemonClient } from './daemon-client.js';
import { callLocalTool, recordAction } from './local-tools.js';
import type { DaemonResponse, ScreenshotData } from './protocol.js';
import { INSTRUCTIONS, MCP_PROTOCOL_VERSION, SERVER_INFO } from './protocol.js';
import { LOCAL_TOOLS, TOOLS, toolToRequest } from './tools.js';

interface RpcMessage {
  jsonrpc?: string;
  id?: number | string | null;
  method?: string;
  params?: Record<string, unknown>;
}

interface RpcReply {
  result?: unknown;
  error?: { code: number; message: string };
}

type ToolResult = {
  content: Array<{ type: string; text?: string; data?: string; mimeType?: string }>;
  isError: boolean;
};

function textResult(text: string, isError = false): ToolResult {
  return { content: [{ type: 'text', text }], isError };
}

function asArgs(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
}

export function startMcpServer(client: DaemonClient, out: NodeJS.WritableStream = process.stdout): void {
  const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  const send = (msg: unknown): void => { out.write(`${JSON.stringify(msg)}\n`); };
  let queue: Promise<void> = Promise.resolve();

  rl.on('line', (line: string) => {
    if (!line.trim()) return;
    // Serialize: MCP clients normally pipeline requests, but device actions
    // must stay ordered (a screenshot must follow the tap that preceded it).
    queue = queue.then(async () => {
      let m: RpcMessage;
      try {
        m = JSON.parse(line) as RpcMessage;
      } catch {
        send({ jsonrpc: '2.0', id: null, error: { code: -32700, message: 'parse error' } });
        return;
      }
      if (m.id === undefined || m.id === null) return; // notification: no reply
      const reply = await handle(client, m);
      if (reply) send({ jsonrpc: '2.0', id: m.id, ...reply });
    }).catch((err: unknown) => {
      process.stderr.write(`[androidagent] request failed: ${String(err)}\n`);
    });
  });
}

async function handle(client: DaemonClient, m: RpcMessage): Promise<RpcReply | undefined> {
  const params = m.params ?? {};
  switch (m.method) {
    case 'initialize': {
      const requested = typeof params['protocolVersion'] === 'string'
        ? params['protocolVersion'] as string
        : MCP_PROTOCOL_VERSION;
      return {
        result: {
          protocolVersion: requested,
          capabilities: { tools: {} },
          serverInfo: { ...SERVER_INFO },
          instructions: INSTRUCTIONS,
        },
      };
    }
    case 'ping':
    case 'logging/setLevel':
      return { result: {} };
    case 'resources/list':
      return { result: { resources: [] } };
    case 'prompts/list':
      return { result: { prompts: [] } };
    case 'tools/list':
      return { result: { tools: TOOLS } };
    case 'tools/call': {
      const name = typeof params['name'] === 'string' ? params['name'] as string : '';
      const args = asArgs(params['arguments']);
      if (!name) return { error: { code: -32602, message: 'missing tool name' } };
      const result = LOCAL_TOOLS.has(name)
        ? localResult(name, args)
        : await deviceResult(client, name, args);
      return { result };
    }
    default:
      return { error: { code: -32601, message: `method not found: ${m.method ?? ''}` } };
  }
}

function localResult(name: string, args: Record<string, unknown>): ToolResult {
  const resp = callLocalTool(name, args);
  if (resp.status !== 'ok') return textResult(resp.error ?? 'local tool error', true);
  return textResult(JSON.stringify(resp.data ?? {}));
}

async function deviceResult(client: DaemonClient, name: string, args: Record<string, unknown>): Promise<ToolResult> {
  if (!TOOLS.some((t) => t.name === name)) return textResult(`unknown tool ${name}`, true);
  let resp: DaemonResponse;
  try {
    resp = await client.call(toolToRequest(name, args));
  } catch (err) {
    recordAction(name, args, false);
    return textResult(err instanceof Error ? err.message : String(err), true);
  }
  recordAction(name, args, resp.status === 'ok');
  if (resp.status !== 'ok') return textResult(resp.error ?? 'daemon error', true);

  if (name === 'screenshot') {
    const shot = resp.data as ScreenshotData | undefined;
    if (!shot?.data) return textResult('daemon returned no image', true);
    return {
      content: [
        { type: 'image', data: shot.data, mimeType: `image/${shot.format}` },
        { type: 'text', text: `${shot.width}x${shot.height} screenshot; tap coordinates are pixels of this image` },
      ],
      isError: false,
    };
  }
  return textResult(JSON.stringify(resp.data ?? {}));
}
