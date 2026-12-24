import test from 'node:test';
import assert from 'node:assert/strict';
import {
  buildBridgeUrl,
  parseReadyPort,
  pickProxyHeaders,
  shouldProxyToBridge,
} from './server-helpers';

test('parseReadyPort extracts valid READY port from bridge stdout', () => {
  assert.equal(parseReadyPort('READY 45123\n'), 45123);
  assert.equal(parseReadyPort('booting...\nREADY 8088\r\n'), 8088);
  assert.equal(parseReadyPort('READY 0\n'), null);
  assert.equal(parseReadyPort('READY 70000\n'), null);
  assert.equal(parseReadyPort('waiting for port'), null);
});

test('shouldProxyToBridge matches only knowledge-sdk API and workbench control routes', () => {
  assert.equal(shouldProxyToBridge('/ui/config'), true);
  assert.equal(shouldProxyToBridge('/ui/demo/sign'), true);
  assert.equal(shouldProxyToBridge('/ui/ekf/semantics'), true);
  assert.equal(shouldProxyToBridge('/v1/health'), true);
  assert.equal(shouldProxyToBridge('/v1/kbs/list'), true);
  assert.equal(shouldProxyToBridge('/v2/admin/overview'), true);
  assert.equal(shouldProxyToBridge('/v2/bridge:tombstone'), true);
  assert.equal(shouldProxyToBridge('/v2/learning:feedback'), true);
  assert.equal(shouldProxyToBridge('/ui'), false);
  assert.equal(shouldProxyToBridge('/ui/assets/workbench.js'), false);
  assert.equal(shouldProxyToBridge('/'), false);
});

test('pickProxyHeaders preserves X-KB-* HMAC headers and drops hop-by-hop headers', () => {
  const picked = pickProxyHeaders({
    Host: 'localhost:3000',
    Connection: 'keep-alive',
    'Content-Type': 'application/json',
    'X-KB-Actor': 'abc',
    'X-KB-Signature': 'deadbeef',
    'X-KB-Demo': '1',
    'X-Tenant-Id': 'demo-org',
    'X-Bridge-Signature': 'v1=abcd',
    Cookie: 'ignored=1',
  });
  assert.deepEqual(picked, {
    'content-type': 'application/json',
    'x-kb-actor': 'abc',
    'x-kb-signature': 'deadbeef',
    'x-kb-demo': '1',
    'x-tenant-id': 'demo-org',
    'x-bridge-signature': 'v1=abcd',
  });
});

test('buildBridgeUrl preserves query strings for signed GET operations', () => {
  assert.equal(
    buildBridgeUrl(41234, '/v1/kbs?params=%7B%7D'),
    'http://127.0.0.1:41234/v1/kbs?params=%7B%7D',
  );
  assert.equal(
    buildBridgeUrl(41234, 'v1/health'),
    'http://127.0.0.1:41234/v1/health',
  );
});
