'use strict';
/**
 * What a setup card and a deep-scan hit carry to a reader who is not the
 * operator: the fields a page draws, named one by one.
 *
 * GET /api/bot/sync/scan answers with what the bot posted. Its account block
 * is scrubbed for everyone but the operator (`scanFor`, routes/sync.js), and
 * its two lists of calls were not: a card and a hit went out with whatever
 * keys they arrived with. A card has carried `margin` (an amount) since the
 * cards were first published, and a key the bot adds to either list tomorrow
 * would reach every reader the same way.
 *
 * AN ALLOWLIST, NOT A SCRUB. `DOLLAR_KEY` and the position-size rule drop the
 * names somebody thought of. This keeps the names somebody listed, so a field
 * added later is the operator's until it is added here. No name on either
 * list is a size or an amount (app/test/scan_public_allowlist.test.js reads
 * the lists against that rule), which is why no value needs a second look.
 *
 * WHAT IS ON THEM. The card as it was (side, levels, ratio, what the fees
 * leave of it, trigger, thesis), and what the scan now says about how the
 * levels were placed: the pullback in ATRs, what the stop and the target came
 * from, the stop's distance in percent, when a paper limit stops resting, and
 * the paper gate's six badges. A deep-scan hit as it was (price, change, RSI,
 * patterns), and the ranked sweep's reading: the side the patterns agree on,
 * how far they agree, the timeframe(s), and the same levels.
 *
 * A badge is `{ gate, state, note }`. The gate is one of six names and the
 * state one of five words; a badge naming anything else is not sent, because
 * a page colours a badge by its state and an unknown word has no colour that
 * is true of it.
 *
 * tests/test_the_website_lists_every_scan_field.py builds a card and a hit
 * with the bot's own builders and fails when one carries a key that is
 * neither listed here nor named there as kept back.
 */

/** A setup card's public fields. `teaser` and `locked` are added by the
 *  visitor's sample (lib/signal_access.js), after this. */
const SCAN_CARD_FIELDS = Object.freeze([
  'symbol', 'direction', 'score',
  'entry', 'stop_loss', 'tp1', 'tp2', 'rr',
  'net_rr', 'rr_fee_losing',
  'book_ratio', 'trigger', 'thesis',
  'entry_offset_atr', 'sl_basis', 'tp_basis', 'sl_pct', 'rsi',
  'limit_rests_until', 'expiry_basis',
  'gates',
]);

/** A deep-scan hit's public fields. */
const DEEPSCAN_HIT_FIELDS = Object.freeze([
  'symbol', 'price', 'chg', 'rsi', 'vol_spike', 'score', 'tf',
  'chart_patterns', 'candle_patterns',
  'direction', 'consensus', 'raw_score', 'score_norm', 'vol_ratio', 'tf_conflict',
  'entry', 'stop_loss', 'tp1', 'tp2', 'rr',
  'entry_offset_atr', 'sl_pct', 'sl_basis', 'tp_basis',
  'no_levels',
]);

/** A pattern row inside a hit. */
const PATTERN_FIELDS = Object.freeze(['name', 'signal', 'confidence']);

/** The six gates a card is badged for (bot/risk/scan_gate_scope.py `CARD_GATES`). */
const SCAN_CARD_GATES = Object.freeze([
  'LIQUIDITY', 'MTF_ALIGNMENT', 'TAKER_3BAR', 'BID_DOMINANCE', 'CONFIDENCE', 'RISK_REWARD',
]);

/** What a gate said of a card. `unread` and `off` are not `pass`. */
const SCAN_GATE_STATES = Object.freeze(['pass', 'soft', 'fail', 'unread', 'off']);

/** A badge's note is one line beside a badge. */
const GATE_NOTE_MAX = 160;

function isRow(v) {
  return Boolean(v) && typeof v === 'object' && !Array.isArray(v);
}

function pick(row, fields) {
  const out = {};
  for (const k of fields) {
    if (Object.prototype.hasOwnProperty.call(row, k)) out[k] = row[k];
  }
  return out;
}

/** The badges of a card: known gates in known states, three fields each. */
function publicGates(list) {
  if (!Array.isArray(list)) return [];
  const out = [];
  for (const b of list) {
    if (!isRow(b)) continue;
    if (!SCAN_CARD_GATES.includes(b.gate) || !SCAN_GATE_STATES.includes(b.state)) continue;
    out.push({
      gate: b.gate,
      state: b.state,
      note: typeof b.note === 'string' ? b.note.slice(0, GATE_NOTE_MAX) : '',
    });
  }
  return out;
}

/** One setup card for a reader who is not the operator. */
function publicCard(card) {
  const out = pick(card, SCAN_CARD_FIELDS);
  // A card with no badges (an older bot) is sent with none: an empty row of
  // badges would say six gates were asked and none answered.
  if ('gates' in out) out.gates = publicGates(out.gates);
  return out;
}

/** One deep-scan hit for a reader who is not the operator. */
function publicHit(hit) {
  const out = pick(hit, DEEPSCAN_HIT_FIELDS);
  if (Array.isArray(out.chart_patterns)) {
    out.chart_patterns = out.chart_patterns.filter(isRow).map((p) => pick(p, PATTERN_FIELDS));
  }
  return out;
}

/**
 * The scan's two lists of calls, each row reduced to its listed fields. A
 * scan that carries neither list is returned with neither; a row that is not
 * an object is not a card and is left out.
 */
function publicScanCalls(scan) {
  if (!isRow(scan)) return scan;
  const out = { ...scan };
  if (Array.isArray(scan.entry_cards)) {
    out.entry_cards = scan.entry_cards.filter(isRow).map(publicCard);
  }
  const ds = scan.deepscan;
  if (isRow(ds) && Array.isArray(ds.hits)) {
    out.deepscan = { ...ds, hits: ds.hits.filter(isRow).map(publicHit) };
  }
  return out;
}

module.exports = {
  SCAN_CARD_FIELDS, DEEPSCAN_HIT_FIELDS, PATTERN_FIELDS,
  SCAN_CARD_GATES, SCAN_GATE_STATES, GATE_NOTE_MAX,
  publicGates, publicCard, publicHit, publicScanCalls,
};
