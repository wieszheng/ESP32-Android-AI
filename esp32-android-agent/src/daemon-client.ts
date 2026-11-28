/**
 * Client for the Go daemon. The wire format is one JSON line in, one JSON
 * line out (upstream cli/internal/daemon/client.go roundTrip).
 *
 * TCP on 127.0.0.1 is the default because Go's AF_UNIX sockets and Node's
 * IPC paths do not interoperate reliably on Windows. macOS/Linux can opt into
 * ANDROID_AGENT_TRANSPORT=unix.
 */

import net from 'node:net';
import type { DaemonRequest, DaemonResponse, Transport } from './protocol.js';
import { mockCall } from './mock.js';

const TIMEOUT_MS = 45_000;

export class DaemonClient {
  constructor(
    private readonly transport: Transport,
    private readonly device?: string,
  ) {}

  describe(): string {
    switch (this.transport.mode) {
      case 'tcp':
        return `tcp://${this.transport.host}:${this.transport.port}`;
      case 'unix':
        return `unix://${this.transport.path}`;
      case 'mock':
        return 'mock (no hardware)';
    }
  }

  async call(request: DaemonRequest): Promise<DaemonResponse> {
    const req: DaemonRequest = this.device && !request.device
      ? { ...request, device: this.device }
      : request;
    if (this.transport.mode === 'mock') return mockCall(req);
    return this.roundTrip(req);
  }

  private roundTrip(req: DaemonRequest): Promise<DaemonResponse> {
    const transport = this.transport;
    if (transport.mode === 'mock') return Promise.resolve(mockCall(req));
    return new Promise<DaemonResponse>((resolve, reject) => {
      const conn = transport.mode === 'tcp'
        ? net.createConnection({ host: transport.host, port: transport.port })
        : net.createConnection({ path: transport.path });

      let buf = '';
      let settled = false;
      const finish = (fn: () => void): void => {
        if (settled) return;
        settled = true;
        conn.destroy();
        fn();
      };

      conn.setTimeout(TIMEOUT_MS);
      conn.on('connect', () => conn.write(`${JSON.stringify(req)}\n`));
      conn.on('data', (chunk: Buffer) => {
        buf += chunk.toString('utf8');
        const end = buf.indexOf('\n');
        if (end < 0) return;
        const line = buf.slice(0, end).trim();
        try {
          const parsed = JSON.parse(line) as DaemonResponse;
          finish(() => resolve(parsed));
        } catch {
          finish(() => reject(new Error(`bad daemon response: ${line.slice(0, 200)}`)));
        }
      });
      conn.on('timeout', () => finish(() => reject(new Error('daemon request timed out'))));
      conn.on('error', (err: Error) => finish(() => reject(new Error(
        `daemon unreachable (${this.describe()}): ${err.message}. Start the Go daemon, or set ANDROID_AGENT_TRANSPORT=mock to verify the MCP contract offline.`,
      ))));
      conn.on('close', () => {
        if (!settled) finish(() => reject(new Error('daemon closed the connection before replying')));
      });
    });
  }
}
