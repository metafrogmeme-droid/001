'use strict';
/**
 * The signal email job (lib/signal_mail.js runOnce, scripts/signal_email_job.js):
 * off unless SIGNAL_EMAIL_ENABLED is on; only to a member who switched email
 * on for that source AND confirmed the address the account holds now AND
 * can receive mail; only signals that came after both; at most once each;
 * at most MAX_PER_HOUR mails an hour, then one digest.
 *
 * Driven on the in-memory database with the real account_mail.notify and
 * the mailer's send captured. Every test runs at its own moment, a month
 * apart, so one test's signals are never inside another's 24-hour window;
 * mails are counted per address, never as a total.
 */
process.env.JWT_SECRET = process.env.JWT_SECRET || 'j'.repeat(64);
process.env.BOT_SYNC_SECRET = 'm'.repeat(48);
process.env.APP_BASE_URL = 'https://app.test';
process.env.MAIL_FROM = 'RUNECLAW <info@example.com>';
delete process.env.PUBLIC_ORIGIN;
delete process.env.DATABASE_URL;
delete process.env.SIGNAL_EMAIL_ENABLED;

const test = require('node:test');
const assert = require('node:assert/strict');

const mailer = require('../lib/mailer');
const sent = [];
let failSends = 0;
mailer.sendMail = async (msg) => {
  if (failSends > 0) { failSends -= 1; throw new Error('421 relay went away'); }
  sent.push(msg);
  return { skipped: false };
};
const realIsConfigured = mailer.isConfigured;
mailer.isConfigured = () => true;

const { pool } = require('../db');
const SP = require('../lib/signal_prefs');
const mail = require('../lib/signal_mail');
const registry = require('../lib/signal_registry');
const prefs = require('../lib/email_prefs');
const T = require('../lib/email_templates');
const { main } = require('../scripts/signal_email_job');

const MIN = 60 * 1000;
const HOUR = 60 * MIN;
const DAY = 24 * HOUR;
const ON = { SIGNAL_EMAIL_ENABLED: '1' };
let moment = Date.parse('2031-01-01T12:00:00Z');
function nextMoment() { moment += 30 * DAY; return new Date(moment); }

let n = 0;
/** A member with email switched on for `sources` at `since`, confirmed then unless told not to. */
async function member(since, sources, { confirm = true, verified = true, email } = {}) {
  n += 1;
  const addr = email || `sj${n}@example.com`;
  const [r] = await pool.execute('INSERT INTO users (email, password_hash) VALUES (?, ?)', [addr, 'x']);
  const u = pool.users.find((x) => x.id === r.insertId);
  u.email_verified = verified;
  for (const s of sources) await SP.setPref(r.insertId, s, { email: true }, since);
  made.push(r.insertId);
  if (confirm) {
    const token = await SP.requestOptIn(r.insertId, addr, since);
    const ok = await SP.confirmOptIn(token, since);
    assert.ok(ok.ok, 'the fixture could not confirm');
  }
  return { id: r.insertId, email: addr, row: u };
}

let k = 0;
async function signal(source, at, title) {
  k += 1;
  const t = title || (source === 'v21' ? `v2.1 flip: SIG${k}` : `Signal: SIG${k}/USDT`);
  const r = await mail.recordEvent({ source, key: `job-${k}`, title: t, at }, at);
  assert.equal(r.stored, true);
  return { id: r.id, title: t };
}

const mailsTo = (m, from) => sent.slice(from).filter((x) => x.to === m.email);

// A member stays subscribed after their test; the next test's signals would
// reach them. Each test starts with everyone before it switched off.
const made = [];
test.beforeEach(async () => {
  for (const id of made.splice(0)) await SP.emailOffAll(id, new Date(moment));
});
const run = (now, extra = {}) => mail.runOnce({ pool, now, env: ON, ...extra });

test('switched off, it reads nothing and sends nothing', async () => {
  const real = pool.execute;
  let reads = 0;
  pool.execute = async function (...a) { reads += 1; return real.apply(this, a); };
  try {
    for (const v of [undefined, '', '0', 'false', 'yes', 'on']) {
      const env = v === undefined ? {} : { SIGNAL_EMAIL_ENABLED: v };
      const from = sent.length;
      const r = await mail.runOnce({ pool, now: nextMoment(), env });
      assert.deepEqual(r, { ran: false, reason: 'flag_off' }, JSON.stringify(v));
      assert.equal(sent.length, from);
      const lines = [];
      assert.equal(await main([], { env, out: (l) => lines.push(l) }), 0);
      assert.match(lines.join('\n'), /off; nothing read, nothing sent/);
    }
  } finally {
    pool.execute = real;
  }
  assert.equal(reads, 0, 'an off run read the database');
  // The other arm: switched on, the same call reads.
  const lines = [];
  assert.equal(await main([], { env: ON, out: (l) => lines.push(l) }), 2, 'the in-memory database is not one to mail from');
  assert.match(lines.join('\n'), /no MySQL database/);
});

test('a confirmed member gets one mail per new signal of a source they switched on, once', async () => {
  const now = nextMoment();
  const a = await member(new Date(now - 3 * HOUR), ['v21']);
  const old = await signal('v21', new Date(now - 25 * HOUR));
  const before = await signal('v21', new Date(now - 4 * HOUR));
  const s1 = await signal('v21', new Date(now - 2 * HOUR));
  const other = await signal('engine', new Date(now - 90 * MIN));
  const from = sent.length;

  const r = await run(now);
  assert.equal(r.ran, true);
  const got = mailsTo(a, from);
  assert.equal(got.length, 1, JSON.stringify(got.map((m) => m.subject)));
  const m = got[0];
  assert.ok(m.subject.includes(s1.title));
  for (const t of [old.title, before.title, other.title]) {
    assert.ok(!(m.subject + m.text).includes(t), `${t} was mailed`);
  }
  assert.ok(m.text.includes(registry.get('v21').label));
  assert.ok(m.text.includes(T.whenText(new Date(now - 2 * HOUR))), m.text);
  assert.match(m.text, /Nothing is placed for you/);
  assert.ok(m.text.includes('https://app.test/dashboard#signals'));
  assert.ok(!/Paper test/.test(m.text), 'a source that is not paper says paper');
  // Its own list: the signal links, never the account-wide opt-out.
  const t = prefs.signalTokenFor(a.id);
  assert.ok(m.text.includes(`you can unsubscribe: https://app.test/email-preferences?signal_token=${t}`), m.text);
  assert.equal(m.listUnsubscribe, `https://app.test/api/email-preferences/signals/unsubscribe?token=${t}`);
  assert.doesNotMatch(m.subject + m.text + m.html, /\$\s?\d|\bsafe\b|\bscam/i);

  const again = await run(new Date(now.getTime() + 5 * MIN));
  assert.equal(mailsTo(a, from).length, 1, 'a second run mailed the same signal again');
  assert.equal(again.ran, true);
});

test('nothing is mailed without a confirmed, verified, real address that has not opted out', async () => {
  const now = nextMoment();
  const since = new Date(now - 3 * HOUR);
  const control = await member(since, ['engine']);
  const waiting = await member(since, ['engine'], { confirm: false });
  const unverified = await member(since, ['engine'], { verified: false });
  const synthetic = await member(since, ['engine'], { email: `telegram-9${n}@telegram.runeclaw.local` });
  const optedOut = await member(since, ['engine']);
  optedOut.row.email_opted_out_at = new Date(now - HOUR);
  const moved = await member(since, ['engine']);
  moved.row.email = `moved-${moved.id}@example.com`;
  const gone = await member(since, ['engine']);
  gone.row.plan = 'deleted';
  await signal('engine', new Date(now - HOUR));
  const from = sent.length;

  const r = await run(now);
  assert.equal(mailsTo(control, from).length, 1, 'the control member was not mailed: the refusals below say nothing');
  for (const [m, why] of [[waiting, 'waiting'], [unverified, 'unverified'], [synthetic, 'synthetic'],
    [optedOut, 'opted out'], [gone, 'deleted']]) {
    assert.equal(mailsTo(m, from).length, 0, `${why}: mailed`);
  }
  assert.equal(sent.slice(from).filter((x) => x.to === moved.row.email || x.to === moved.email).length, 0,
    'a confirmation for the old address mailed the new one');
  for (const c of ['not_confirmed', 'unverified', 'undeliverable', 'opted_out']) {
    assert.ok(r.counts[c] >= 1, `${c} not counted: ${JSON.stringify(r.counts)}`);
  }
});

test('switching email on later, or confirming later, mails only what came after both', async () => {
  const now = nextMoment();
  const a = await member(new Date(now - 5 * HOUR), ['engine'], { confirm: false });
  const beforeConfirm = await signal('engine', new Date(now - 4 * HOUR));
  const token = await SP.requestOptIn(a.id, a.email, new Date(now - 3 * HOUR));
  assert.ok((await SP.confirmOptIn(token, new Date(now - 3 * HOUR))).ok);
  const after = await signal('engine', new Date(now - 2 * HOUR));
  // v21 switched on only now: its earlier signal is not news to this member.
  const v21Earlier = await signal('v21', new Date(now - 90 * MIN));
  await SP.setPref(a.id, 'v21', { email: true }, new Date(now - 60 * MIN));
  const v21Later = await signal('v21', new Date(now - 30 * MIN));
  const from = sent.length;
  await run(now);
  const subjects = mailsTo(a, from).map((m) => m.subject).join('\n');
  assert.ok(subjects.includes(after.title));
  assert.ok(subjects.includes(v21Later.title));
  assert.ok(!subjects.includes(beforeConfirm.title), 'a signal from before the confirmation was mailed');
  assert.ok(!subjects.includes(v21Earlier.title), 'a signal from before email was switched on was mailed');
});

test('a member whose row cannot be read is skipped and counted, never mailed by default', async () => {
  const now = nextMoment();
  const a = await member(new Date(now - 3 * HOUR), ['engine']);
  const b = await member(new Date(now - 3 * HOUR), ['engine']);
  await signal('engine', new Date(now - HOUR));
  const real = pool.execute;
  pool.execute = async function (sql, params) {
    if (/FROM signal_email_deliveries/i.test(sql) && Number(params[0]) === a.id) throw new Error('read failed');
    return real.call(this, sql, params);
  };
  const from = sent.length;
  let r;
  try { r = await run(now); } finally { pool.execute = real; }
  assert.equal(mailsTo(a, from).length, 0, 'unreadable deliveries were read as none');
  assert.equal(mailsTo(b, from).length, 1);
  assert.ok(r.counts.unreadable >= 1);
  const lines = [];
  assert.equal(await main([], {
    env: ON, out: (l) => lines.push(l), db: { backend: () => 'mysql', pool }, runOnce: async () => r,
  }), 1, 'a run with an unreadable member exits 0');
});

test('more than the hourly allowance becomes one digest, and what was held back goes in the next one', async () => {
  const now = nextMoment();
  const a = await member(new Date(now - 6 * HOUR), ['engine', 'v21']);
  const first = [];
  for (let i = 0; i < mail.MAX_PER_HOUR; i += 1) first.push(await signal('engine', new Date(now - 50 * MIN + i * MIN)));
  let from = sent.length;
  await run(now);
  assert.equal(mailsTo(a, from).length, mail.MAX_PER_HOUR, 'within the allowance, one mail each');

  // Three more within the same hour: the allowance is spent, nothing goes.
  const t2 = new Date(now.getTime() + 10 * MIN);
  const held = [];
  for (let i = 0; i < 3; i += 1) held.push(await signal(i ? 'engine' : 'v21', new Date(t2.getTime() - (3 - i) * MIN)));
  from = sent.length;
  const r2 = await run(t2);
  assert.equal(mailsTo(a, from).length, 0, 'the seventh mail of the hour went out');
  assert.ok(r2.counts.held >= 1);

  // An hour on: one digest with all three, not three mails.
  const t3 = new Date(now.getTime() + 70 * MIN);
  from = sent.length;
  await run(t3);
  const got = mailsTo(a, from);
  assert.equal(got.length, 1);
  for (const s of held) assert.ok(got[0].text.includes(s.title), `${s.title} is not in the digest`);
  assert.match(got[0].subject, /3 new/);
  assert.match(got[0].text, /Nothing is placed for you/);

  // Eight at once with the whole allowance free: one digest of eight.
  const b = await member(new Date(now - 6 * HOUR), ['v21']);
  const t4 = new Date(now.getTime() + 5 * HOUR);
  const burst = [];
  for (let i = 0; i < 8; i += 1) burst.push(await signal('v21', new Date(t4.getTime() - (20 - i) * MIN)));
  from = sent.length;
  await run(t4);
  const d = mailsTo(b, from);
  assert.equal(d.length, 1, `${d.length} mails for eight signals`);
  for (const s of burst) assert.ok(d[0].text.includes(s.title));
});

test('within the allowance, nothing held back: one mail each, and a lone signal is never a digest', async () => {
  const now = nextMoment();
  const a = await member(new Date(now - 6 * HOUR), ['engine']);
  await signal('engine', new Date(now - 40 * MIN));
  await signal('engine', new Date(now - 30 * MIN));
  let from = sent.length;
  await run(now);
  const two = mailsTo(a, from);
  assert.equal(two.length, 2);
  assert.ok(two.every((m) => !/new signals/i.test(m.subject)), 'a digest within the allowance');
  const t2 = new Date(now.getTime() + 10 * MIN);
  await signal('engine', new Date(t2.getTime() - MIN));
  from = sent.length;
  await run(t2);
  assert.equal(mailsTo(a, from).length, 1);
});

test('a lone signal held back by a full hour still goes as one instant mail', () => {
  // Driven on planMail: the run's template is chosen by how many signals a
  // mail carries, so only the recorded kind tells a lone digest apart.
  const now = new Date('2026-12-01T12:00:00Z');
  const full = Array.from({ length: mail.MAX_PER_HOUR }, (_, i) => ({
    event_id: 100 + i, kind: 'instant', sent_at: new Date(now.getTime() - (50 - i) * MIN),
  }));
  // Arrived while that hour was full, planned once it has emptied.
  const held = (i) => ({ id: i, created_at: new Date(now.getTime() - (30 - i) * MIN) });
  const later = new Date(now.getTime() + 15 * MIN);
  const lone = mail.planMail([held(1)], full, later);
  assert.equal(lone.kind, 'instant');
  assert.equal(lone.mails.length, 1);
  // Both arms: two held-back signals go together, as a digest.
  const two = mail.planMail([held(1), held(2)], full, later);
  assert.equal(two.kind, 'digest');
  assert.deepEqual(two.mails.map((m) => m.length), [2]);
});

test('a signal another run claimed first is not mailed again', async () => {
  // Two runs that overlap both read "nothing sent yet"; the claim decides.
  // The read is blinded here, as the slower run's was, and the claim is
  // what finds out.
  const now = nextMoment();
  const a = await member(new Date(now - 3 * HOUR), ['engine']);
  const b = await member(new Date(now - 3 * HOUR), ['engine']);
  const s = await signal('engine', new Date(now - HOUR));
  await pool.execute(mail.SQL.claim, [a.id, s.id, 'instant', now]);
  const blind = {
    execute: (sql, args) => (sql === mail.SQL.deliveries ? Promise.resolve([[]]) : pool.execute(sql, args)),
  };
  const from = sent.length;
  const r = await mail.runOnce({ pool: blind, now, env: ON });
  assert.equal(mailsTo(a, from).length, 0, 'a signal claimed by another run was mailed');
  assert.equal(r.counts.already_claimed, 1);
  assert.equal(mailsTo(b, from).length, 1, 'a free claim was not mailed');
});

test('a digest mode sends at most one digest an hour', async () => {
  const now = nextMoment();
  const a = await member(new Date(now - 6 * HOUR), ['engine']);
  await signal('engine', new Date(now - 40 * MIN));
  await signal('engine', new Date(now - 30 * MIN));
  let from = sent.length;
  await run(now, { mode: 'digest' });
  assert.equal(mailsTo(a, from).length, 1);
  await signal('engine', new Date(now.getTime() + 5 * MIN));
  from = sent.length;
  await run(new Date(now.getTime() + 10 * MIN), { mode: 'digest' });
  assert.equal(mailsTo(a, from).length, 0, 'a second digest inside the hour');
  from = sent.length;
  await run(new Date(now.getTime() + 61 * MIN), { mode: 'digest' });
  assert.equal(mailsTo(a, from).length, 1);
});

test('a claim comes before the send, and a failed send stops the run with the rest unclaimed', async () => {
  const now = nextMoment();
  const a = await member(new Date(now - 3 * HOUR), ['engine']);
  const b = await member(new Date(now - 3 * HOUR), ['engine']);
  const s = await signal('engine', new Date(now - HOUR));
  const claims = () => pool.signalDeliveries.filter((d) => Number(d.event_id) === s.id).map((d) => Number(d.user_id));
  failSends = 1;
  const from = sent.length;
  const r = await run(now);
  failSends = 0;
  assert.equal(r.stopped, 'send_failed');
  assert.deepEqual(claims(), [a.id], 'the failed send was not claimed, or the next member was');
  assert.equal(mailsTo(b, from).length, 0);
  await run(new Date(now.getTime() + 5 * MIN));
  assert.equal(mailsTo(a, from).length, 0, 'a claimed send was retried');
  assert.equal(mailsTo(b, from).length, 1, 'the member after the failure was not mailed on the next run');
  const lines = [];
  assert.equal(await main([], {
    env: ON, out: (l) => lines.push(l), db: { backend: () => 'mysql', pool }, runOnce: async () => r,
  }), 1);
});

test('--dry-run counts and claims nothing; a run that cannot send claims nothing', async () => {
  const now = nextMoment();
  const a = await member(new Date(now - 3 * HOUR), ['engine']);
  await signal('engine', new Date(now - HOUR));
  const claimed = () => pool.signalDeliveries.filter((d) => Number(d.user_id) === a.id).length;
  const from = sent.length;
  const dry = await run(now, { dryRun: true });
  assert.ok(dry.counts.would_send >= 1);
  assert.equal(claimed(), 0);
  assert.equal(mailsTo(a, from).length, 0);

  mailer.isConfigured = () => false;
  try {
    const r = await run(now);
    assert.equal(r.ran, false);
    assert.equal(r.reason, 'cannot_run');
    assert.ok(r.problems.includes('mailer_not_configured'));
  } finally {
    mailer.isConfigured = () => true;
  }
  const keyed = process.env.BOT_SYNC_SECRET;
  delete process.env.BOT_SYNC_SECRET;
  try {
    const r = await run(now);
    assert.equal(r.ran, false);
    assert.ok(r.problems.includes('no_unsubscribe_key'), JSON.stringify(r));
  } finally {
    process.env.BOT_SYNC_SECRET = keyed;
  }
  assert.equal(claimed(), 0);
  assert.equal(mailsTo(a, from).length, 0);
  // The other arm: able to send, it sends.
  await run(now);
  assert.equal(mailsTo(a, from).length, 1);
  assert.equal(claimed(), 1);
});

test('the script prints counts, never an address', async () => {
  const now = nextMoment();
  const a = await member(new Date(now - 3 * HOUR), ['v21']);
  await signal('v21', new Date(now - HOUR));
  const lines = [];
  const code = await main(['--dry-run'], {
    env: ON, now, out: (l) => lines.push(l), db: { backend: () => 'mysql', pool },
  });
  assert.equal(code, 0, lines.join('\n'));
  const all = lines.join('\n');
  assert.match(all, /dry run/);
  assert.ok(!all.includes(a.email) && !/@/.test(all), 'the script printed an address');
});

test('the paper line is said only for a paper source; a mail never names a price', () => {
  const base = 'https://app.test';
  const vars = (paper) => ({
    base, title: 'Signal: BTC/USDT', source_label: 'Engine signals', when: '2031-01-01 12:00 UTC',
    paper, unsubscribe_url: `${base}/email-preferences?signal_token=x`,
  });
  const paper = T.render('signal', vars(true));
  const live = T.render('signal', vars(false));
  assert.ok(paper.text.includes('Paper test · not financial advice'));
  assert.ok(!live.text.includes('Paper test'));
  const digest = (p) => T.render('signal_digest', {
    base, count: '2', lines: ['a', 'b'], paper: p, unsubscribe_url: `${base}/email-preferences?signal_token=x`,
  });
  assert.ok(digest(true).text.includes('Paper test · not financial advice'));
  assert.ok(!digest(false).text.includes('Paper test'));
  assert.throws(() => T.render('signal_digest', {
    base, count: '0', lines: [], paper: false, unsubscribe_url: 'u',
  }), /lines/);
  assert.deepEqual(mail.mailVars([{ source: 'v21', title: 'v2.1 flip: BTC', event_at: new Date(0) }]).paper,
    registry.get('v21').paper);
});

test.after(() => { mailer.isConfigured = realIsConfigured; });
