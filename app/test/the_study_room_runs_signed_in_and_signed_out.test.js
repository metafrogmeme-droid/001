'use strict';
/**
 * The study room (public/learn.html) runs for every visitor, signed in or not.
 *
 * 2026-10-30: the commit that moved the page onto the HttpOnly session cookie
 * deleted `var tok = …` but left four reads of `tok` behind. Every visitor
 * then hit `ReferenceError: tok is not defined`:
 *
 *   - load() threw before its signed-out branch, so a signed-out visitor got
 *     no "Sign in" note and a live Save button that could only fail;
 *   - loadLessons() threw inside a try whose catch is silent, so the lesson
 *     shelf never rendered for anyone;
 *   - openLesson() threw while building the lesson, so no lesson opened;
 *   - loadLetter() threw, so a signed-in reader never got the Study Letter.
 *
 * The existing learn_* tests scan the page's source for strings, and the
 * strings were all still there. This one runs the page's own inline script in
 * a vm against a stub DOM and a stub fetch, and asserts what each kind of
 * visitor sees and which reads each one sends.
 *
 * The page's reading of "signed in" is the `rc_auth=1` cookie flag, the same
 * test app.js's hasSessionCookie() makes. A legacy localStorage token with no
 * cookie is not a session this page can use: its api() sends cookies only and
 * no Authorization header, and i18n-core.js trades such a token for the
 * cookie and reloads. So that visitor is asserted to get the signed-out room
 * until the reload, rather than private reads that would all 401.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const PAGE = path.join(__dirname, '..', 'public', 'learn.html');
const HTML = fs.readFileSync(PAGE, 'utf8');

/** The page's one inline script: a `<script>` tag with no attributes. */
function inlineScript() {
  const blocks = [...HTML.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]);
  assert.equal(blocks.length, 1, `learn.html should carry exactly one inline <script>, found ${blocks.length}`);
  return blocks[0];
}

/** Every id in the page (static markup and the html its script writes), with its tag's `hidden` attribute. */
function pageIds() {
  const ids = new Map();
  for (const m of HTML.matchAll(/<[a-z][^<>]*?\sid="([A-Za-z0-9_-]+)"[^<>]*>/g)) {
    if (!ids.has(m[1])) ids.set(m[1], /\shidden(\s|>|=)/.test(m[0]));
  }
  return ids;
}

const TODAY = new Date().toISOString().slice(0, 10);
const LESSONS = [{ slug: 'stops', title: 'Stops' }, { slug: 'exits', title: 'Exits' }];

/** What the server answers, by path. Anything unlisted is a 404 the test will see in `requests`. */
function answer(url) {
  const routes = {
    '/api/learn/lessons': { lessons: LESSONS },
    '/api/learn/lessons/exits': { html: '<p>Exit plans.</p>', quiz: [] },
    '/api/learn/diary': { entries: [], streak: 0, total: 0 },
    [`/api/learn/diary/${TODAY}`]: { entry: null, trades: [], nudges: [] },
    '/api/learn/progress': { done: ['stops'] },
    '/api/learn/tutor/status': { ready: true },
    '/api/learn/letter': { letter: { parts: [{ tid: 'lw.test_line', en: 'Three entries this week.', params: {} }] } },
  };
  const body = routes[url];
  return { ok: body !== undefined, status: body === undefined ? 404 : 200, json: () => Promise.resolve(body ?? { error: 'not found' }) };
}

/** Let every awaited fetch and every rejection settle. */
async function settle() {
  for (let i = 0; i < 10; i++) await new Promise((r) => setImmediate(r));
}

/** Run the page's inline script for a visitor with this cookie and localStorage, then open the lesson "exits". */
async function visit({ cookie, stored = {} }) {
  const els = {};
  for (const [id, hidden] of pageIds()) {
    const listeners = {};
    els[id] = {
      id, hidden, value: '', disabled: false, innerHTML: '', textContent: '', style: {}, listeners,
      addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    };
  }
  const requests = [];
  const errors = [];
  const onRejection = (e) => errors.push(e);
  process.on('unhandledRejection', onRejection);
  try {
    const context = {
      window: {},
      document: {
        cookie,
        readyState: 'complete',
        getElementById: (id) => els[id] || null,
        querySelector: () => null,
        addEventListener() {},
      },
      location: { hash: '', pathname: '/learn', search: '' },
      history: { replaceState() {} },
      localStorage: { getItem: (k) => (k in stored ? stored[k] : null), setItem() {}, removeItem() {} },
      fetch: (url) => { requests.push(url); return Promise.resolve(answer(url)); },
      setTimeout, clearTimeout,
    };
    try {
      vm.runInNewContext(inlineScript(), context, { filename: 'learn.html <script>' });
    } catch (e) { errors.push(e); }
    await settle();

    const shelf = els.lessons.innerHTML;
    const click = (els.lessons.listeners.click || [])[0];
    assert.ok(click, 'the lesson shelf registers a click handler');
    await click({
      preventDefault() {},
      target: { closest: (sel) => (sel === '[data-lesson]' ? { getAttribute: () => 'exits' } : null) },
    });
    await settle();
    return { els, requests, errors, shelf, lesson: els.lessons.innerHTML };
  } finally {
    process.removeListener('unhandledRejection', onRejection);
  }
}

const PRIVATE_READS = ['/api/learn/diary', `/api/learn/diary/${TODAY}`, '/api/learn/progress', '/api/learn/tutor/status', '/api/learn/letter'];

test('a signed-out visitor gets the room with no error: a sign-in note, the lessons, no private reads', async () => {
  const v = await visit({ cookie: '' });
  assert.deepEqual(v.errors.map(String), [], 'the page threw while it ran for a signed-out visitor');

  assert.match(v.els.saveNote.textContent, /Sign in to open your study room/, 'the signed-out note is shown');
  assert.equal(v.els.save.disabled, true, 'Save is disabled when nobody is signed in');
  assert.equal(v.els.body.disabled, true, 'the diary box is disabled when nobody is signed in');

  assert.match(v.shelf, /data-lesson="stops"/, 'the lesson shelf renders for a signed-out visitor');
  assert.match(v.shelf, /data-lesson="exits"/);
  assert.equal(v.els.lessonProg.textContent, '', 'opening a lesson clears the shelf\'s progress line');
  assert.match(v.lesson, /Exit plans\./, 'a lesson opens for a signed-out visitor');
  assert.match(v.lesson, /id="lessonBack"/);
  assert.doesNotMatch(v.lesson, /id="lessonDone"/, 'nobody signed in is offered "Mark as read"');

  assert.equal(v.els.tutorBox.hidden, true, 'the tutor stays hidden when nobody is signed in');
  assert.equal(v.els.lwPanel.hidden, true, 'the Study Letter stays hidden when nobody is signed in');
  assert.deepEqual(v.requests, ['/api/learn/lessons', '/api/learn/lessons/exits'],
    'a signed-out visitor reads only the public lessons');
});

test('a signed-in visitor (the rc_auth cookie) gets the diary, progress, tutor, letter and "Mark as read"', async () => {
  const v = await visit({ cookie: 'lang=en; rc_auth=1' });
  assert.deepEqual(v.errors.map(String), [], 'the page threw while it ran for a signed-in visitor');

  for (const url of PRIVATE_READS) assert.ok(v.requests.includes(url), `a signed-in visitor reads ${url}`);
  assert.doesNotMatch(v.els.saveNote.textContent, /Sign in/, 'a signed-in visitor is not told to sign in');
  assert.equal(v.els.save.disabled, false, 'Save stays live for a signed-in visitor');
  assert.equal(v.els.body.disabled, false);

  assert.match(v.shelf, /✓ Stops/, 'progress read from the account marks the read lesson');
  assert.match(v.shelf, /data-lesson="exits">Exits</, 'an unread lesson carries no tick');
  assert.equal(v.els.tutorBox.hidden, false, 'the tutor shows when its status says ready');
  assert.equal(v.els.lwPanel.hidden, false, 'the Study Letter shows');
  assert.match(v.els.lwBody.innerHTML, /Three entries this week\./);

  assert.match(v.lesson, /Exit plans\./);
  assert.match(v.lesson, /id="lessonDone"[^>]*data-slug="exits"/, 'a signed-in reader is offered "Mark as read" on an unread lesson');
});

test('a legacy localStorage token without the cookie gets the signed-out room, not private reads that 401', async () => {
  const v = await visit({ cookie: '', stored: { token: 'legacy-placeholder' } });
  assert.deepEqual(v.errors.map(String), []);
  assert.match(v.els.saveNote.textContent, /Sign in to open your study room/);
  for (const url of PRIVATE_READS) assert.ok(!v.requests.includes(url), `no cookie, no ${url}`);
});

test('the flag the page reads is the one app.js reads', () => {
  const app = fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'app.js'), 'utf8');
  const flag = String.raw`/(^|;\s*)rc_auth=1(\s*;|\s*$)/.test(document.cookie || '')`;
  assert.ok(app.includes(flag), 'app.js hasSessionCookie() tests the rc_auth flag this way');
  assert.ok(inlineScript().includes(`var signedIn = ${flag};`), 'learn.html derives signedIn with the same test');
});
