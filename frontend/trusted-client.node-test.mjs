import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { PassThrough } from 'node:stream';
import { spawn } from 'node:child_process';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve, sep, basename } from 'node:path';
import { validateConfiguration, forwardTaskRequest, handleRoute, privateConfiguration, waitForDailyPage } from './trusted-client.mjs';

const token = 'a'.repeat(64);
const frontend = 'http://127.0.0.1:4173';

test('actual broker exits on malformed bootstrap while private stdin stays open', async () => {
  const child = spawn(process.execPath, [fileURLToPath(new URL('./trusted-client.mjs', import.meta.url))], {
    stdio: ['pipe', 'pipe', 'pipe'], env: {},
  });
  let stderr = ''; let stdout = '';
  child.stderr.setEncoding('utf8'); child.stderr.on('data', data => { stderr += data; });
  child.stdout.setEncoding('utf8'); child.stdout.on('data', data => { stdout += data; });
  child.stdin.on('error', () => {});
  const exited = new Promise((resolve, reject) => {
    child.once('error', reject);
    child.once('close', (code, signal) => resolve({ code, signal }));
  });
  let timeout;
  try {
    child.stdin.write('not-json\n'); // Intentionally do not end the parent's private pipe.
    const result = await Promise.race([exited, new Promise((_, reject) => {
      timeout = setTimeout(() => reject(new Error('broker retained private stdin after failure')), 5000);
    })]);
    assert.deepEqual(result, { code: 1, signal: null });
    assert.equal(stdout, '');
    assert.equal(stderr, 'trusted_client_unavailable\n');
  } finally {
    clearTimeout(timeout);
    if (child.exitCode === null && child.signalCode === null) child.kill();
    child.stdin.destroy();
    await exited;
  }
});

async function fixture(callback) {
  const server = http.createServer(callback);
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const api = `http://127.0.0.1:${server.address().port}`;
  return { server, api, config: validateConfiguration({ frontend_url: frontend, task_api_url: api, capability: token }),
    close: () => new Promise(resolve => { server.close(resolve); server.closeAllConnections(); }) };
}

test('actual broker exits when main page closes without browser disconnect and with stdin open', async () => {
  const parent = process.env.REVERSE_AGENT_TASK_DB_DIR || tmpdir();
  await mkdir(parent, { recursive: true });
  const directory = await mkdtemp(join(parent, 'broker-page-close-'));
  const sdk = join(directory, 'sdk.mjs');
  const loader = join(directory, 'loader.mjs');
  const ready = await fixture((_request, response) => response.end('ready'));
  let child; let exited; let timeout;
  try {
    await writeFile(sdk, `import { EventEmitter } from 'node:events';
import assert from 'node:assert/strict';
export const chromium = { async launch() {
  const browser = new EventEmitter();
  browser.close = async () => { process.stdout.write('fixture_browser_closed\\n'); };
  browser.newContext = async (options) => {
    assert.deepEqual(options, { serviceWorkers: 'block', viewport: null });
    return ({
    route: async () => {},
    newPage: async () => {
      const page = new EventEmitter();
      page.goto = async () => { setTimeout(() => page.emit('close'), 50); };
      return page;
    },
    });
  };
  return browser;
} };
`);
    await writeFile(loader, `export async function resolve(specifier, context, nextResolve) {
  if (specifier === 'playwright-core') return { url: new URL('./sdk.mjs', import.meta.url).href, shortCircuit: true };
  return nextResolve(specifier, context);
}
`);
    child = spawn(process.execPath, ['--no-warnings', '--experimental-loader', pathToFileURL(loader).href,
      fileURLToPath(new URL('./trusted-client.mjs', import.meta.url))], { stdio: ['pipe', 'pipe', 'pipe'], env: {} });
    let stdout = ''; let stderr = '';
    child.stdout.setEncoding('utf8'); child.stdout.on('data', data => { stdout += data; });
    child.stderr.setEncoding('utf8'); child.stderr.on('data', data => { stderr += data; });
    child.stdin.on('error', () => {});
    exited = new Promise((resolve, reject) => {
      child.once('error', reject);
      child.once('close', (code, signal) => resolve({ code, signal }));
    });
    child.stdin.write(JSON.stringify({ frontend_url: ready.api, task_api_url: 'http://127.0.0.1:1', capability: token }) + '\n');
    const result = await Promise.race([exited, new Promise((_, reject) => {
      timeout = setTimeout(() => reject(new Error('broker retained stdin after main page closed')), 5000);
    })]);
    assert.deepEqual(result, { code: 0, signal: null }, stderr);
    const lines = stdout.trim().split('\n');
    assert.deepEqual(JSON.parse(lines[0]), { state: 'ready', pid: child.pid });
    assert.deepEqual(lines.slice(1), ['fixture_browser_closed']);
    assert.equal(stderr, '');
    assert.ok(!stdout.includes(token));
  } finally {
    clearTimeout(timeout);
    if (child) {
      if (child.exitCode === null && child.signalCode === null) child.kill();
      child.stdin.destroy();
      await exited;
    }
    await ready.close();
    assert.ok(resolve(directory).startsWith(resolve(parent) + sep) && basename(directory).startsWith('broker-page-close-'));
    await rm(directory, { recursive: true, force: true });
  }
});
function req(api, extra = {}) {
  return { url: api + '/api/tasks', frameUrl: frontend + '/settings', method: 'GET', headers: {}, ...extra };
}

test('native transport authenticates without changing renderer headers', async () => {
  let authenticated = false; let cookie = false;
  const f = await fixture((request, response) => {
    authenticated = request.headers['x-nerelan-client-capability'] === token && request.headers.origin === frontend;
    cookie = Boolean(request.headers.cookie || request.headers.authorization);
    response.setHeader('content-type', 'application/json'); response.end('{"tasks":[]}');
  });
  try {
    const renderer = req(f.api, { headers: { Cookie: 'renderer-cookie', Authorization: 'renderer-bearer' } });
    const response = await forwardTaskRequest(renderer, f.config);
    assert.equal(response.status, 200); assert.equal(authenticated, true); assert.equal(cookie, false);
    assert.equal(Object.keys(renderer.headers).some(k => k.toLowerCase().includes('capability')), false);
    assert.equal(JSON.stringify(response.headers).includes(token), false);
  } finally { await f.close(); }
});

for (const kind of ['foreign-origin', 'foreign-frame', 'not-api', 'method', 'credentials', 'body-limit']) {
  test(`deny ${kind} before any outbound request`, async () => {
    let calls = 0;
    const f = await fixture((_, response) => { calls++; response.end('{}'); });
    try {
      const value = req(f.api);
      if (kind === 'foreign-origin') value.url = 'http://127.0.0.1:1/api/tasks';
      if (kind === 'foreign-frame') value.frameUrl = 'http://evil.example/';
      if (kind === 'not-api') value.url = f.api + '/other';
      if (kind === 'method') value.method = 'DELETE';
      if (kind === 'credentials') value.url = f.api.replace('http://', 'http://u:p@') + '/api/tasks';
      if (kind === 'body-limit') value.body = Buffer.alloc(256 * 1024 + 1);
      await assert.rejects(forwardTaskRequest(value, f.config)); assert.equal(calls, 0);
    } finally { await f.close(); }
  });
}

test('redirect never sends a capability to the second origin', async () => {
  let leaked = false;
  const destination = await fixture((_, response) => { leaked = true; response.end('{}'); });
  const source = await fixture((_, response) => { response.writeHead(302, { Location: destination.api + '/api/tasks' }); response.end(); });
  try {
    await assert.rejects(forwardTaskRequest(req(source.api), source.config), /client_redirect_denied/);
    await new Promise(resolve => setTimeout(resolve, 25)); assert.equal(leaked, false);
  } finally { await source.close(); await destination.close(); }
});

test('response echo and cookies cannot expose native capability', async () => {
  const f = await fixture((_, response) => { response.end(token); });
  try { await assert.rejects(forwardTaskRequest(req(f.api), f.config), /client_sensitive_response_denied/); }
  finally { await f.close(); }
  const cookies = await fixture((_, response) => { response.setHeader('set-cookie', 'opaque=' + token); response.end('{}'); });
  try { assert.equal('set-cookie' in (await forwardTaskRequest(req(cookies.api), cookies.config)).headers, false); }
  finally { await cookies.close(); }
});

test('the user has time to finish a native project selection or local delivery', async () => {
  const f = await fixture((_, response) => {
    setTimeout(() => response.end('{}'), 10_100);
  });
  try {
    await Promise.all(['/api/projects/choose-local', '/api/tasks/local-task/deliver-local', '/api/tasks/local-task/delivery-recovery'].map(async (path) => {
      const request = { ...req(f.api), method: 'POST', url: f.api + path };
      assert.equal((await forwardTaskRequest(request, f.config)).status, 200);
    }));
  } finally {
    await f.close();
  }
});

test('owner-window checks and activation can finish after the ordinary request deadline', async () => {
  const f = await fixture((_, response) => {
    setTimeout(() => response.end('{}'), 10_100);
  });
  try {
    await Promise.all(['request', 'preflight', 'activate'].map(async action => {
      const request = { ...req(f.api), method: 'POST', url: f.api + '/api/owner-window/' + action };
      assert.equal((await forwardTaskRequest(request, f.config)).status, 200);
    }));
  } finally {
    await f.close();
  }
});

test('owner-window activation keeps the caller timeout override', async () => {
  const f = await fixture(() => {});
  try {
    const request = { ...req(f.api), method: 'POST', url: f.api + '/api/owner-window/activate' };
    await assert.rejects(forwardTaskRequest(request, f.config, { timeout: 30 }), /client_transport_timeout/);
  } finally {
    await f.close();
  }
});

test('slow backend is bounded with a fixed error', async () => {
  const f = await fixture(() => {});
  try { await assert.rejects(forwardTaskRequest(req(f.api), f.config, { timeout: 30 }), /client_transport_timeout/); }
  finally { await f.close(); }
});

test('oversized response is denied', async () => {
  const f = await fixture((_, response) => { response.end(Buffer.alloc(8 * 1024 * 1024 + 1)); });
  try { await assert.rejects(forwardTaskRequest(req(f.api), f.config), /client_response_too_large/); }
  finally { await f.close(); }
});

test('route fulfillment keeps secret out of browser network request', async () => {
  const f = await fixture((_, response) => { response.end('{}'); });
  let response;
  const headers = { Accept: 'application/json' };
  try {
    await handleRoute({ request: () => ({ url: () => f.api + '/api/tasks', method: () => 'GET',
      headers: () => headers, postDataBuffer: () => null, frame: () => ({ url: () => frontend }) }),
      fulfill: async value => { response = value; } }, f.config);
    assert.equal(response.status, 200); assert.deepEqual(headers, { Accept: 'application/json' });
    assert.equal(JSON.stringify(response.headers).includes(token), false);
  } finally { await f.close(); }
});

test('private bootstrap accepts one bounded in-memory packet', async () => {
  const stream = new PassThrough();
  const promise = privateConfiguration(stream);
  stream.write(JSON.stringify({ frontend_url: frontend, task_api_url: 'http://127.0.0.1:8766', capability: token }) + '\n');
  const result = await promise; stream.end();
  assert.equal(result.api, 'http://127.0.0.1:8766'); assert.equal(result.frontend, frontend);
});

for (const kind of ['malformed', 'oversized', 'empty']) {
  test(`private bootstrap ${kind} is sanitized`, async () => {
    const stream = new PassThrough(); const promise = privateConfiguration(stream);
    if (kind === 'malformed') stream.write(token + '\n');
    if (kind === 'oversized') stream.write('x'.repeat(8193));
    stream.end();
    await assert.rejects(promise, error => error.message === 'client_bootstrap_failed' && !error.message.includes(token));
  });
}

test('configuration rejects non-loopback and credential URLs', () => {
  for (const url of ['https://127.0.0.1:4173', 'http://evil.example:4173', 'http://u:p@127.0.0.1:4173', frontend + '?cap=' + token]) {
    assert.throws(() => validateConfiguration({ frontend_url: url, task_api_url: 'http://127.0.0.1:8766', capability: token }), /client_configuration_invalid/);
  }
});

test('daily readiness requires the matching rendered revision, never just navigation', async () => {
  const sha = '1'.repeat(40);
  const packet = { frontend_url: frontend, task_api_url: 'http://127.0.0.1:9266', capability: token };
  for (const daily_sha of ['', 'bad', 'a'.repeat(39), 'f'.repeat(40) + '\\n', null, [sha]]) {
    assert.throws(() => validateConfiguration({ ...packet, daily_sha }), /client_configuration_invalid/);
  }
  await waitForDailyPage({}, validateConfiguration(packet).daily);
  const { daily } = validateConfiguration({ ...packet, daily_sha: sha });
  assert.equal(daily, sha);
  let rendered = null;
  let overlay = false;
  const page = { async waitForFunction(read, arg, options) {
    assert.equal(arg, null);
    assert.ok(options.timeout > 0);
    globalThis.document = { querySelector(selector) {
      if (selector === 'vite-error-overlay') return overlay;
      assert.equal(selector, '#root [data-daily-ready]');
      return rendered === null ? null : { getAttribute: () => rendered };
    } };
    try {
      const state = read();
      if (state === false) throw new Error('still_waiting');
      return { jsonValue: async () => state };
    } finally { delete globalThis.document; }
  } };
  await assert.rejects(waitForDailyPage(page, daily), /still_waiting/);
  rendered = '2'.repeat(40);
  await assert.rejects(waitForDailyPage(page, daily), /daily_page_unavailable/);
  rendered = sha;
  overlay = true;
  await assert.rejects(waitForDailyPage(page, daily), /daily_page_unavailable/);
  overlay = false;
  await waitForDailyPage(page, daily);
});
