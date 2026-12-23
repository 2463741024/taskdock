import assert from 'node:assert/strict';
import { test } from 'node:test';
import { MAX_RESPONSE_BYTES, assertAuthPageUrl, platformFetch, platformResponse } from '../../build/ai/dist/http.js';

test('platform replies remain readable and preserve their status and headers', async (t) => {
  t.mock.method(globalThis, 'fetch', async () => new Response('{"code":0,"data":{"ok":true}}', {
    status: 201,
    headers: { 'Content-Type': 'application/json', 'X-Synthetic': 'yes' },
  }));
  const response = await platformResponse('https://agent.minimax.cn/test');
  assert.equal(response.status, 201);
  assert.equal(response.headers.get('X-Synthetic'), 'yes');
  assert.equal((await response.json()).data.ok, true);
});

test('oversized platform replies are stopped before JSON parsing', async (t) => {
  let cancelled = false;
  t.mock.method(globalThis, 'fetch', async () => new Response(new ReadableStream({
    start(controller) {
      controller.enqueue(new Uint8Array(MAX_RESPONSE_BYTES));
      controller.enqueue(new Uint8Array(1));
    },
    cancel() { cancelled = true; },
  })));
  await assert.rejects(platformFetch('https://agent.minimax.cn/test'),
    error => error.code === 'FORMAT' && error.message.includes('大小限制'));
  assert.equal(cancelled, true);
});

test('body transport failure remains a safe network error without upstream details', async (t) => {
  t.mock.method(globalThis, 'fetch', async () => new Response(new ReadableStream({
    pull(controller) { controller.error(new Error('synthetic-secret-do-not-echo')); },
  })));
  await assert.rejects(platformFetch('https://agent.minimax.cn/test'),
    error => error.code === 'NETWORK' && !error.message.includes('synthetic-secret'));
});

test('known failure statuses do not wait for a body, while raw callers can still read it', async (t) => {
  let status;
  let read = false;
  let cancelled = 0;
  let raw = false;
  t.mock.method(globalThis, 'fetch', async () => {
    if (raw) return new Response('{"error":"synthetic"}', { status });
    return new Response(new ReadableStream({
      pull() { read = true; throw new Error('synthetic failed body'); },
      cancel() { cancelled++; return Promise.reject(new Error('synthetic cleanup failure')); },
    }, { highWaterMark: 0 }), { status });
  });
  for (const [value, code] of [[401, 'AUTH_EXPIRED'], [403, 'FORBIDDEN'], [429, 'RATE_LIMITED']]) {
    status = value;
    await assert.rejects(platformFetch('https://agent.minimax.cn/test'), error => error.code === code);
  }
  assert.equal(read, false);
  assert.equal(cancelled, 3);
  raw = true;
  const response = await platformResponse('https://agent.minimax.cn/test');
  assert.equal(response.status, 429);
  assert.equal((await response.json()).error, 'synthetic');
});

test('platform and authorization URLs refuse credentials and nonstandard ports', async () => {
  for (const url of ['https://user@agent.minimax.cn/test', 'https://agent.minimax.cn:444/test']) {
    await assert.rejects(platformResponse(url), error => error.code === 'HOST_NOT_ALLOWED');
  }
  for (const url of ['https://user@account.minimax.cn/login', 'https://account.minimax.cn:444/login']) {
    assert.throws(() => assertAuthPageUrl(url), error => error.code === 'HOST_NOT_ALLOWED');
  }
});
