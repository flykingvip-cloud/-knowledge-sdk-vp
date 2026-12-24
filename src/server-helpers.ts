/**
 * Pure helper utilities for bridging Express requests to the local Python
 * knowledge-sdk stdlib server.
 */

export function parseReadyPort(chunk: string): number | null {
  const match = chunk.match(/(?:^|\n)READY\s+(\d+)(?:\r?\n|$)/);
  if (!match) {
    return null;
  }
  const port = Number.parseInt(match[1], 10);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    return null;
  }
  return port;
}

export function shouldProxyToBridge(pathname: string): boolean {
  return (
    pathname === '/ui/config' ||
    pathname === '/ui/demo/sign' ||
    pathname.startsWith('/ui/ekf/') ||
    pathname === '/v1' ||
    pathname.startsWith('/v1/') ||
    pathname.startsWith('/v2/admin/') ||
    pathname === '/v2/bridge:tombstone' ||
    pathname === '/v2/learning:feedback'
  );
}

const FORWARDED_HEADER_ALLOWLIST = new Set([
  'content-type',
  'accept',
  'x-kb-actor',
  'x-kb-timestamp',
  'x-kb-nonce',
  'x-kb-signature',
  'x-kb-agent',
  'x-kb-purpose',
  'x-kb-demo',
  'x-kb-connector-contract',
  'x-kb-connector-platform',
  'x-kb-connector-timestamp',
  'x-kb-connector-nonce',
  'x-kb-connector-signature',
  'x-tenant-id',
  'x-principal-id',
  'x-agent-id',
  'x-openbot-role',
  'x-bridge-contract',
  'x-bridge-timestamp',
  'x-bridge-nonce',
  'x-bridge-signature',
  'idempotency-key',
  'authorization',
]);

export function pickProxyHeaders(
  incoming: Record<string, string | string[] | undefined>,
): Record<string, string> {
  const result: Record<string, string> = {};
  for (const [rawKey, rawValue] of Object.entries(incoming)) {
    const key = rawKey.toLowerCase();
    if (!FORWARDED_HEADER_ALLOWLIST.has(key) || rawValue === undefined) {
      continue;
    }
    result[key] = Array.isArray(rawValue) ? rawValue.join(', ') : rawValue;
  }
  return result;
}

export function buildBridgeUrl(port: number, originalUrl: string): string {
  const normalized = originalUrl.startsWith('/') ? originalUrl : `/${originalUrl}`;
  return `http://127.0.0.1:${port}${normalized}`;
}
