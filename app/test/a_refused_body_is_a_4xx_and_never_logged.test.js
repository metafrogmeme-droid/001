'use strict';
/**
 * A request body the JSON parser refuses is the caller's mistake. Not JSON is
 * answered 400 "Malformed JSON body" and an over-limit body 413 "Payload too
 * large", only when body-parser marked the error `expose`. Every other error
 * stays a 500, and none of the body's bytes reach the log: a refusal is
 * logged by its type, method and path.
 *
 * Before this file, `POST /api/auth/login` with a body that was not JSON went
 * from body-parser's own 400 straight into the generic error handler at the
 * end of server.js, which answered 500 "Internal server error" and logged
 * `err.stack || err.message`. From Node 20 on, V8's JSON.parse message quotes
 * the start of its input:
 *
 *     SyntaxError: Unexpected token 'A', "Authorizat"... is not valid JSON
 *
 * so a client that pasted a header block, a cookie or a half-written login
 * body had its first characters written to the server log, and was told the
 * server had failed when the request had. An over-limit body took the same
 * road to the same 500 on every route without a cap of its own.
 *
 * The harness below is a real Express app with the real parser and the real
 * refusal handler. Its last handler stands in for the generic 500 in
 * server.js and records that it was reached, so each test can say which of
 * the two answered. Where the handler sits in server.js is checked against the
 * source at the end.
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const zlib = require('node:zlib');
const express = require('express');

const refusal = require('../lib/body_refusal');
const panic = require('../routes/panic');
const { codeOnly } = require('./helpers/code_only');
const { fakeAnthropicKey } = require('./fake_secrets');

const SERVER = fs.readFileSync(path.join(__dirname, '..', 'server.js'), 'utf8');
const LIB = fs.readFileSync(path.join(__dirname, '..', 'lib', 'body_refusal.js'), 'utf8');

// Bodies a client can really send by mistake. Each carries a marker that must
// never be seen again outside the request. The key is assembled at run time
// (`fake_secrets.js`), so the tree holds no contiguous key-shaped literal.
const SECRET = fakeAnthropicKey();
const BAD_BODIES = [
  ['a pasted header block', `Authorization: Bearer ${SECRET}`, ['Authoriz', 'Bearer', SECRET]],
  ['a pasted cookie', 'Cookie: session=s3ss10nZZ; csrf=c5rfZZ', ['Cookie', 'session=', 's3ss10nZZ', 'c5rfZZ']],
  ['a login body cut short', '{"email":"a@example.com","password":"hunter2ZZ"', ['hunter2ZZ', 'a@example.com']],
  ['a bare JSON string, refused by the strict parser', '"hunter2ZZ"', ['hunter2ZZ']],
  ['a trailing comma', '{"password":"hunter2ZZ",}', ['hunter2ZZ']],
];

function captureConsole() {
  const lines = [];
  const saved = {};
  for (const name of ['log', 'info', 'warn', 'error', 'debug']) {
    saved[name] = console[name];
    console[name] = (...args) => { lines.push(args.map(String).join(' ')); };
  }
  return {
    lines,
    restore() { for (const name of Object.keys(saved)) console[name] = saved[name]; },
  };
}

/** The order server.js uses: route caps, then the global parser, the routes,
 *  the refusal handler, and the generic 500 last. */
function harness() {
  const seen = { sink: 0, routed: 0 };
  const app = express();
  app.use('/api/panic', panic.capBody);
  app.use('/api/small', express.json({ limit: '1kb' }));
  app.use(express.json({ limit: '1mb' }));
  app.post('/api/auth/login', (req, res) => { seen.routed += 1; res.json({ ok: true, keys: Object.keys(req.body) }); });
  app.post('/api/small', (req, res) => { seen.routed += 1; res.json({ ok: true }); });
  app.post('/api/panic', (req, res) => { seen.routed += 1; res.json({ ok: true }); });
  app.post('/api/boom', () => { throw new Error('a fault of ours'); });
  app.post('/api/server-side-body-fault', (req, res, next) => {
    const err = new Error('stream is not readable');
    err.type = 'stream.not.readable';
    err.status = 500;
    next(err);
  });
  app.use(refusal.handler);
  app.use((err, req, res, next) => {
    seen.sink += 1;
    console.error('Unhandled error:', err.stack || err.message);
    res.status(500).json({ error: 'Internal server error' });
  });
  return new Promise((resolve) => {
    const server = app.listen(0, '127.0.0.1', () => {
      resolve({ server, seen, base: `http://127.0.0.1:${server.address().port}` });
    });
  });
}

function post(base, route, body, headers) {
  return fetch(base + route, {
    method: 'POST',
    headers: Object.assign({ 'content-type': 'application/json' }, headers || {}),
    body,
  });
}

// ── what the caller is told ───────────────────────────────────────────

test('a body that is not JSON is answered 400, not 500', async () => {
  const h = await harness();
  const cap = captureConsole();
  try {
    for (const [what, body] of BAD_BODIES) {
      const r = await post(h.base, '/api/auth/login', body);
      assert.equal(r.status, 400, `${what}: answered ${r.status}`);
      assert.deepEqual(await r.json(), { error: 'Malformed JSON body' }, what);
      assert.equal(r.headers.get('cache-control'), 'no-store', what);
    }
    assert.equal(h.seen.sink, 0, 'a refused body reached the generic 500');
    assert.equal(h.seen.routed, 0, 'a refused body reached the route');
  } finally {
    cap.restore();
    h.server.close();
  }
});

test('the 400 is a fixed sentence that echoes nothing it was sent', async () => {
  const h = await harness();
  const cap = captureConsole();
  try {
    const answers = new Set();
    for (const [what, body, markers] of BAD_BODIES) {
      const r = await post(h.base, '/api/auth/login', body);
      const text = await r.text();
      answers.add(text);
      for (const m of markers) assert.ok(!text.includes(m), `${what}: the response carried ${JSON.stringify(m)}`);
    }
    assert.equal(answers.size, 1, `five different bodies got different answers: ${[...answers].join(' | ')}`);
  } finally {
    cap.restore();
    h.server.close();
  }
});

test('a valid body still reaches its route', async () => {
  // The other arm: a handler that refused everything would pass every test above.
  const h = await harness();
  try {
    const r = await post(h.base, '/api/auth/login', JSON.stringify({ email: 'a@example.com', password: 'x' }));
    assert.equal(r.status, 200);
    assert.deepEqual(await r.json(), { ok: true, keys: ['email', 'password'] });
    assert.equal(h.seen.routed, 1);
    assert.equal(h.seen.sink, 0);
  } finally {
    h.server.close();
  }
});

test('an over-limit body is 413 on a route without a cap of its own', async () => {
  const h = await harness();
  const cap = captureConsole();
  try {
    const big = JSON.stringify({ pad: 'x'.repeat(2048) });
    const r = await post(h.base, '/api/small', big);
    assert.equal(r.status, 413);
    assert.deepEqual(await r.json(), { error: 'Payload too large' });
    assert.equal(h.seen.sink, 0, 'an over-limit body reached the generic 500');
    assert.deepEqual(cap.lines, ['[body] refused entity.too.large POST /api/small']);
  } finally {
    cap.restore();
    h.server.close();
  }
});

test('the 413 sentence is the one the route caps already answer', async () => {
  // Panic, Silent Fee, the firewall and the incident pack each answer their own
  // over-limit body with this sentence. The global answer says the same thing,
  // so a client cannot tell which parser refused it.
  const h = await harness();
  try {
    const r = await post(h.base, '/api/panic', JSON.stringify({ pad: 'x'.repeat(panic.bodyLimitBytes + 1024) }));
    assert.equal(r.status, 413);
    // The global answer is this sentence too (the test above).
    assert.equal((await r.json()).error, 'Payload too large');
  } finally {
    h.server.close();
  }
});

test('a route cap that passes a parse failure on gets the same 400', async () => {
  // panic.capBody answers 413 itself and hands every other parser error to
  // next(err): that error used to land on the generic 500 too.
  const h = await harness();
  const cap = captureConsole();
  try {
    const r = await post(h.base, '/api/panic', `Authorization: Bearer ${SECRET}`);
    assert.equal(r.status, 400);
    assert.deepEqual(await r.json(), { error: 'Malformed JSON body' });
    assert.equal(h.seen.sink, 0);
    assert.ok(!cap.lines.join('\n').includes(SECRET), 'the cap\'s parse failure logged the body');
  } finally {
    cap.restore();
    h.server.close();
  }
});

test('an encoding or charset the parser cannot read stays a 500, and its log carries nothing it was sent', async () => {
  // Only a parse failure and an over-limit body are answered as the caller's.
  // These two go on to the generic 500 as they always did. Their messages name
  // a header value, never the body, which is never read.
  const h = await harness();
  const cap = captureConsole();
  try {
    const br = await post(h.base, '/api/auth/login',
      zlib.brotliCompressSync('{"password":"hunter2ZZ"}'), { 'content-encoding': 'br' });
    assert.equal(br.status, 500);
    assert.deepEqual(await br.json(), { error: 'Internal server error' });
    const latin = await post(h.base, '/api/auth/login', '{"password":"hunter2ZZ"}',
      { 'content-type': 'application/json; charset=latin1' });
    assert.equal(latin.status, 500);
    assert.deepEqual(await latin.json(), { error: 'Internal server error' });
    assert.equal(h.seen.sink, 2);
    assert.equal(h.seen.routed, 0);
  } finally {
    cap.restore();
    h.server.close();
  }
  const log = cap.lines.join('\n');
  assert.ok(!log.includes('hunter2ZZ'), log);
  assert.ok(!log.includes('[body] refused'), `a refusal outside the two was logged as one:\n${log}`);
});

test('a fault that is ours still reaches the generic 500, stack and all', async () => {
  // The handler takes refusals and nothing else. A route that throws, and a
  // body-stream fault the parser itself calls a 500, both go on.
  const h = await harness();
  const cap = captureConsole();
  try {
    const boom = await post(h.base, '/api/boom', '{}');
    assert.equal(boom.status, 500);
    const stream = await post(h.base, '/api/server-side-body-fault', '{}');
    assert.equal(stream.status, 500);
    assert.equal(h.seen.sink, 2);
    assert.ok(cap.lines.some((l) => l.includes('a fault of ours') && l.includes('    at ')),
      'the generic 500 no longer logs a stack');
  } finally {
    cap.restore();
    h.server.close();
  }
});

// ── what the log is told ──────────────────────────────────────────────

test('a refused body never reaches the log, and the refusal does', async () => {
  const h = await harness();
  const cap = captureConsole();
  try {
    for (const [, body] of BAD_BODIES) await post(h.base, '/api/auth/login', body);
  } finally {
    cap.restore();
    h.server.close();
  }
  const log = cap.lines.join('\n');
  for (const [what, , markers] of BAD_BODIES) {
    for (const m of markers) assert.ok(!log.includes(m), `${what}: the log carried ${JSON.stringify(m)}`);
  }
  // V8's own wording, which is the carrier of the leak: it must not be logged
  // even for a body that happens to hold nothing secret.
  assert.ok(!/is not valid JSON|Unexpected token|position \d+/.test(log), `the parser's message was logged:\n${log}`);
  // The positive arm: an operator can still see what was refused and where,
  // and the line holds the error's type, the method and the path, nothing else.
  assert.deepEqual(cap.lines,
    BAD_BODIES.map(() => '[body] refused entity.parse.failed POST /api/auth/login'));
});

test('the logged path loses its query string and any secret-shaped segment', async () => {
  const h = await harness();
  const cap = captureConsole();
  try {
    await post(h.base, `/api/auth/login?token=${SECRET}`, 'not json');
    // The global parser runs before routing, so a path no route serves is
    // parsed, refused and logged all the same.
    await post(h.base, `/api/auth/login/${SECRET}`, 'not json');
  } finally {
    cap.restore();
    h.server.close();
  }
  const log = cap.lines.join('\n');
  assert.equal(cap.lines.filter((l) => l.includes('/api/auth/login')).length, 2, log);
  assert.ok(!log.includes(SECRET) && !log.includes('token='), log);
});

// A response that throws if anything is written to it, and the errors handed on.
function handedOn(err) {
  const handed = [];
  const res = { headersSent: false, set() { throw new Error('answered'); }, status() { throw new Error('answered'); } };
  refusal.handler(err, { method: 'POST', originalUrl: '/x' }, res, (e) => handed.push(e));
  return handed;
}

/** What the handler answers an error with, and what it logs. */
function answered(err) {
  const res = {
    headersSent: false, headers: {}, code: null, body: null,
    set(k, v) { this.headers[k] = v; return this; },
    status(c) { this.code = c; return this; },
    json(b) { this.body = b; return this; },
  };
  const handed = [];
  const cap = captureConsole();
  try {
    refusal.handler(err, { method: 'POST', originalUrl: '/api/x?token=t' }, res, (e) => handed.push(e));
  } finally {
    cap.restore();
  }
  return { status: res.code, body: res.body, handed, log: cap.lines };
}

const bodyParserError = (type, status, expose) => Object.assign(new Error('x'), { type, status, expose });

test('an exposed parse failure is a 400 and an exposed over-limit body a 413', () => {
  // The positive arm of the three tests below, at the handler itself.
  assert.deepEqual(answered(bodyParserError('entity.parse.failed', 400, true)),
    { status: 400, body: { error: 'Malformed JSON body' }, handed: [],
      log: ['[body] refused entity.parse.failed POST /api/x'] });
  assert.deepEqual(answered(bodyParserError('entity.too.large', 413, true)),
    { status: 413, body: { error: 'Payload too large' }, handed: [],
      log: ['[body] refused entity.too.large POST /api/x'] });
});

test('a refusal body-parser did not mark expose goes on to the 500', () => {
  // `expose` is body-parser's own word that the error is the client's and
  // safe to answer. Without it, nothing here answers.
  for (const type of ['entity.parse.failed', 'entity.too.large']) {
    const status = type === 'entity.parse.failed' ? 400 : 413;
    for (const expose of [false, undefined, 'true', 1]) {
      const err = bodyParserError(type, status, expose);
      assert.deepEqual(handedOn(err), [err], `${type} with expose ${String(expose)} was answered`);
    }
  }
});

test('only a parse failure and an over-limit body are answered: every other parser error goes on to the 500', () => {
  // Exposed 4xx errors body-parser and raw-body raise, none of them answered
  // here: they stay what they were before this handler, a 500.
  for (const [type, status] of [['request.aborted', 400], ['request.size.invalid', 400],
    ['encoding.unsupported', 415], ['charset.unsupported', 415], ['entity.verify.failed', 403],
    ['parameters.too.many', 413], ['', 400], [undefined, 400],
    // A type that names a property every object has is not a refusal either.
    ['constructor', undefined], ['toString', undefined], ['__proto__', undefined]]) {
    const err = bodyParserError(type, status, true);
    assert.deepEqual(handedOn(err), [err], `${String(type)} was answered as a refusal`);
  }
});

test('a refusal whose status is not the one body-parser gives its type is not taken', () => {
  // The status is body-parser's reading, not this handler's: a 5xx says the
  // server failed, and that goes on to the generic 500 whatever the type.
  for (const [type, statuses] of [['entity.parse.failed', [500, 503, 413, undefined, '400']],
    ['entity.too.large', [400, 500, undefined, '413']]]) {
    for (const status of statuses) {
      const err = bodyParserError(type, status, true);
      assert.deepEqual(handedOn(err), [err], `${type} with status ${String(status)} was answered as a refusal`);
    }
  }
});

test('a refusal after the headers went out is left to Express', () => {
  // A second answer cannot be written; Express's own handler closes the socket.
  const err = bodyParserError('entity.parse.failed', 400, true);
  const handed = [];
  const res = { headersSent: true, set() { throw new Error('answered'); }, status() { throw new Error('answered'); } };
  const cap = captureConsole();
  try {
    refusal.handler(err, { method: 'POST', originalUrl: '/x' }, res, (e) => handed.push(e));
  } finally {
    cap.restore();
  }
  assert.deepEqual(handed, [err]);
});

test('the handler reads no message, stack or body off the error', () => {
  // The driven tests try five bodies; this holds for every body. The three
  // properties are where body-parser and V8 put the request's bytes.
  const code = codeOnly(LIB);
  for (const prop of ['message', 'stack', 'body']) {
    assert.ok(!new RegExp(`\\berr(?:or)?\\s*\\.\\s*${prop}\\b`).test(code),
      `lib/body_refusal.js reads err.${prop}`);
  }
});

// ── where it sits in server.js ────────────────────────────────────────

test('server.js registers the refusal handler once, after every parser and before the generic 500', () => {
  const code = codeOnly(SERVER);
  const marker = "app.use(require('./lib/body_refusal').handler)";
  const at = code.indexOf(marker);
  assert.ok(at > 0, 'the refusal handler is not registered');
  assert.equal(code.indexOf(marker, at + 1), -1, 'the refusal handler is registered twice');
  const sink = code.indexOf("res.status(500).json({ error: 'Internal server error' })");
  assert.ok(sink > 0, 'the generic 500 is gone');
  assert.ok(at < sink, 'the refusal handler must stand before the generic 500');
  const lastParser = code.lastIndexOf('express.json(');
  assert.ok(lastParser > 0 && lastParser < at, 'a body parser is mounted after the refusal handler');
  // Nothing but the generic 500 between the two: an error handler slipped in
  // between would see refusals first.
  const between = code.slice(at + marker.length, sink);
  assert.equal((between.match(/app\.use\(/g) || []).length, 1, `something else is mounted between them:\n${between}`);
});
