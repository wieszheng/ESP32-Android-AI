#!/usr/bin/env node
/**
 * androidagent MCP server entry.
 *
 *   ANDROID_AGENT_TRANSPORT=mock npm run dev      # offline contract check
 *   ANDROID_AGENT_TRANSPORT=tcp  npm run dev      # real Go daemon on 127.0.0.1:27201
 *
 * stdout is reserved for JSON-RPC. Diagnostics go to stderr.
 */

import { DaemonClient } from './daemon-client.js';
import { startMcpServer } from './mcp-server.js';
import { deviceFromEnv, transportFromEnv } from './protocol.js';

function main(): void {
  const client = new DaemonClient(transportFromEnv(), deviceFromEnv());
  process.stderr.write(`[androidagent] mcp ready · ${client.describe()}\n`);
  startMcpServer(client);
}

try {
  main();
} catch (err) {
  process.stderr.write(`[androidagent] fatal: ${err instanceof Error ? err.message : String(err)}\n`);
  process.exitCode = 1;
}
