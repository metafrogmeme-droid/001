'use strict';
/**
 * The paper door's own words, in the reader's language.
 *
 * #857 drew the Deep Scan card's "Open Trade" button through the page's
 * translator, in all fourteen languages. #856 replaced that button with the
 * "Open paper trade" door (js/paper-ticket-model.js), whose label and tooltip
 * were written in English only, so on every surface that carries the door a
 * reader in another language got an English button, on the Deep Scan card
 * beside a translated sentence about it.
 *
 * The word on the button is a promise ("paper" opens a ticket that can only
 * fill a paper book), so the translation has two ways to go wrong that an
 * English-only test cannot see:
 *
 *   - THE WRONG ROW. A LIVE account's button drawn with the paper row would
 *     say "paper" on a ticket that may place live. Both arms are driven with
 *     a translator that answers a different token for every key.
 *   - NO ROW. A translator that answers nothing, a non-string, or throws must
 *     leave the English word, never an empty button.
 *
 * What the button CARRIES is untouched by the language: the payload is the
 * same bytes with and without a translator.
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const PT = require('../public/js/paper-ticket-model.js');
const i18n = require('../public/js/i18n.js');

const RAW = fs.readFileSync(path.join(__dirname, '..', 'public', 'js', 'dashboard.js'), 'utf8');
const esc = (v) => String(v == null ? '' : v)
  .replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);

const HIT = { symbol: 'ETH/USDT', side: 'SHORT', entry: 1586.1, stop: 1612, target: 1540.2,
  orderType: 'limit', placement: { entry_offset_atr: 0.15, sl_basis: 'cap_pct', sl_pct: 1.633 }, src: 'deepscan' };

/** A button's parts: label, title, payload text. */
function parts(html) {
  const m = /^<button type="button" class="[^"]*" data-ppaper="([^"]*)" title="([^"]*)">([^<]*)<\/button>$/.exec(html);
  assert.ok(m, `not one paper door: ${html}`);
  return { payload: m[1], title: m[2], label: m[3] };
}

const KEYS = ['dd.pd_open_paper', 'dd.pd_open_ticket', 'dd.pd_title_paper', 'dd.pd_title_ticket'];
/** A translator that answers a token naming the key it was asked for. */
const tokens = (key) => `«${key}»`;

test('the door names four words, each with a key and its English', () => {
  assert.deepEqual(Object.keys(PT.WORDS).sort(), ['paper', 'ticket', 'titlePaper', 'titleTicket']);
  assert.deepEqual(Object.values(PT.WORDS).map((w) => w.key).sort(), KEYS.slice().sort());
  // The English is what the door always said, and the constants are one copy.
  assert.equal(PT.WORDS.paper.en, 'Open paper trade');
  assert.equal(PT.WORDS.ticket.en, 'Open trade ticket');
  assert.equal(PT.WORDS.paper.en, PT.LABEL_PAPER);
  assert.equal(PT.WORDS.ticket.en, PT.LABEL_TICKET);
});

test('a paper account\'s button is drawn with the paper rows, a LIVE account\'s with the ticket rows', () => {
  const paper = parts(PT.buttonHtml(HIT, { loggedIn: true, mode: 'PAPER', esc, T: tokens }));
  assert.equal(paper.label, '«dd.pd_open_paper»');
  assert.equal(paper.title, '«dd.pd_title_paper»');
  const live = parts(PT.buttonHtml(HIT, { loggedIn: true, mode: 'LIVE', esc, T: tokens }));
  assert.equal(live.label, '«dd.pd_open_ticket»');
  assert.equal(live.title, '«dd.pd_title_ticket»');
  // A mode nobody read is not LIVE: it gets the paper button, in any language.
  const unread = parts(PT.buttonHtml(HIT, { loggedIn: true, mode: null, esc, T: tokens }));
  assert.equal(unread.label, '«dd.pd_open_paper»');
});

test('the translator is asked with the English beside the key, so a missing row falls back to it', () => {
  const asked = [];
  const T = (key, en) => { asked.push([key, en]); return en; };
  const b = parts(PT.buttonHtml(HIT, { loggedIn: true, mode: 'PAPER', esc, T }));
  const byKey = (a, c) => (a[0] < c[0] ? -1 : 1);
  assert.deepEqual(asked.slice().sort(byKey),
    [[PT.WORDS.paper.key, PT.WORDS.paper.en], [PT.WORDS.titlePaper.key, PT.WORDS.titlePaper.en]].sort(byKey));
  assert.equal(b.label, 'Open paper trade');
});

test('no translator, or one that answers nothing, leaves the English word and never an empty button', () => {
  const english = PT.buttonHtml(HIT, { loggedIn: true, mode: 'PAPER', esc });
  assert.equal(parts(english).label, 'Open paper trade');
  assert.match(parts(english).title, /^Opens the paper trade ticket/);
  const broken = [() => '', () => '   ', () => null, () => undefined, () => 7, () => ({}),
    () => { throw new Error('translator down'); }, 'not a function', null];
  for (const T of broken) {
    assert.equal(PT.buttonHtml(HIT, { loggedIn: true, mode: 'PAPER', esc, T }), english, String(T));
  }
  const liveEnglish = PT.buttonHtml(HIT, { loggedIn: true, mode: 'LIVE', esc });
  assert.equal(parts(liveEnglish).label, 'Open trade ticket');
  for (const T of broken) {
    assert.equal(PT.buttonHtml(HIT, { loggedIn: true, mode: 'LIVE', esc, T }), liveEnglish, String(T));
  }
});

test('the language changes the words and nothing the button carries', () => {
  for (const mode of ['PAPER', 'LIVE', null]) {
    const plain = parts(PT.buttonHtml(HIT, { loggedIn: true, mode, esc }));
    const said = parts(PT.buttonHtml(HIT, { loggedIn: true, mode, esc, T: tokens }));
    assert.equal(said.payload, plain.payload);
    assert.notEqual(said.label, plain.label);
  }
  // A translated word is escaped like any other text on the page.
  const sharp = parts(PT.buttonHtml(HIT, { loggedIn: true, mode: 'PAPER', esc, T: () => '<b>"x"</b>' }));
  assert.equal(sharp.label, '&lt;b&gt;&quot;x&quot;&lt;/b&gt;');
  assert.equal(sharp.title, '&lt;b&gt;&quot;x&quot;&lt;/b&gt;');
  // Signed out there is still no button, whatever the language.
  assert.equal(PT.buttonHtml(HIT, { loggedIn: false, mode: 'PAPER', esc, T: tokens }), '');
});

// ── the page hands the door its translator ────────────────────────────────

function between(a, b) {
  const i = RAW.indexOf(a);
  const j = RAW.indexOf(b, i);
  assert.ok(i > 0 && j > i, `dashboard.js lost a marker: ${a}`);
  assert.equal(RAW.indexOf(a, i + 1), -1, `marker matches twice: ${a}`);
  return RAW.slice(i, j + b.length);
}

/** The dashboard's own `paperDoorButton`, lifted as written, on a page whose
 *  translator is `T` and whose account mode was last read as `mode`. */
function pageDoor(T, mode) {
  const MODE_END = "if (pf.mode === 'PAPER') return 'PAPER';\n    return null;\n  }";
  const ctx = vm.createContext({
    self: { PaperTicketModel: PT }, esc, T, LOGGED_IN: true,
    cache: { portfolio: mode ? { mode } : null },
    toast: () => {}, closeSymModal: () => {}, showView: () => {}, location: { hash: '' },
    getPortfolio: () => Promise.resolve(null),
  });
  vm.runInContext(`${between('function readMode(pf) {', MODE_END)}
    ${between('// ── the "Open paper trade" door: start', '// ── the "Open paper trade" door: end')}
    this.paperDoorButton = paperDoorButton;`, ctx);
  return ctx.paperDoorButton;
}

test('every surface\'s door is drawn through the page\'s translator', () => {
  const italian = (key, en) => (i18n.STRINGS[key] && i18n.STRINGS[key].it) || en;
  const paper = parts(pageDoor(italian, 'PAPER')(HIT, 'btn btn--sm btn--primary'));
  assert.equal(paper.label, esc(i18n.STRINGS['dd.pd_open_paper'].it));
  assert.equal(paper.title, esc(i18n.STRINGS['dd.pd_title_paper'].it));
  assert.notEqual(paper.label, 'Open paper trade');
  const live = parts(pageDoor(italian, 'LIVE')(HIT));
  assert.equal(live.label, esc(i18n.STRINGS['dd.pd_open_ticket'].it));
  assert.equal(live.title, esc(i18n.STRINGS['dd.pd_title_ticket'].it));
  // An English page is the page it was.
  const en = parts(pageDoor((k, e) => e, 'PAPER')(HIT));
  assert.equal(en.label, 'Open paper trade');
  // One call site draws the button, so one translator reaches all six surfaces.
  const { codeOnly } = require('./helpers/code_only.js');
  assert.equal((codeOnly(RAW).match(/\.buttonHtml\(/g) || []).length, 1);
});

// ── the rows ──────────────────────────────────────────────────────────────

test('all four rows are written in every language, and the English row is the door\'s own', () => {
  const LANGS = i18n.LANGS.map((l) => l.code);
  assert.equal(LANGS.length, 14);
  for (const w of Object.values(PT.WORDS)) {
    const row = i18n.STRINGS[w.key];
    assert.ok(row, `no i18n row for ${w.key}`);
    assert.equal(row.en, w.en, `${w.key}: the English row drifted from the door's own word`);
    for (const lang of LANGS) {
      assert.equal(typeof row[lang], 'string', `${w.key} [${lang}]`);
      assert.ok(row[lang].trim().length > 0, `${w.key} [${lang}] is empty`);
      assert.ok(!/\b(safe|scam)\b/i.test(row[lang]), `${w.key} [${lang}]: ${row[lang]}`);
    }
  }
});

test('in every language the two buttons read differently, and only the paper one promises paper', () => {
  const LANGS = i18n.LANGS.map((l) => l.code);
  const row = (name) => i18n.STRINGS[PT.WORDS[name].key];
  for (const lang of LANGS) {
    assert.notEqual(row('paper')[lang], row('ticket')[lang], `[${lang}] one label for two promises`);
    assert.notEqual(row('titlePaper')[lang], row('titleTicket')[lang], `[${lang}] one tooltip for two promises`);
    // The ordinary ticket's tooltip names LIVE in every language (the mode is
    // an untranslated product word across the site); the paper one does not.
    assert.match(row('titleTicket')[lang], /LIVE/, `[${lang}] the ordinary ticket's tooltip must name LIVE mode`);
    assert.doesNotMatch(row('titlePaper')[lang], /LIVE/, `[${lang}] the paper tooltip must not name LIVE mode`);
  }
  assert.doesNotMatch(row('ticket').en + ' ' + row('titleTicket').en, /paper/i);
  assert.match(row('paper').en + ' ' + row('titlePaper').en, /paper/i);
});
