/**
 * THE v2.1 RECEIPTS on /v21-receipts (GET /api/v21/receipts), and the
 * delivery line /call/<key> draws for one v2.1 receipt.
 *
 * Every v2.1 flip the bot announced with receipts on was sealed before it was
 * sent (Provable Calls v12), and the bot reported afterwards when Telegram
 * took the message into each chat. "Delivered N s after the seal" is
 * Telegram's own timestamp on the message minus the seal's time, in whole
 * seconds: two clocks, so a negative N is said to be the clocks disagreeing.
 *
 * Three answers about delivery, never two. "Not reported" is not "not
 * delivered", and neither is a zero.
 *
 * A day without a call has a receipt of its own (Provable Calls v13): the
 * bot's claim, sealed the next day, that it read every market at all 96
 * closes and announced no flip. A day with neither is "no record", which is
 * not "no call", and a day over too recently for its "no call" to be sealed
 * yet is "pending", which is neither. A day whose records disagree says so.
 *
 * `readView` throws on an answer it cannot read, so the page shows an error
 * state instead of a day with no receipts. A visitor sees the market, the
 * close, the seal and the delivery; a signed-in member also gets the sealed
 * payload, and the side and the levels come from it, so what is shown is
 * what was hashed.
 *
 * A module rather than a closure in the page, so a test can drive it.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.V21ReceiptsModel = api;
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const DAY_STATES = ['open', 'calls', 'no_call', 'pending', 'no_record', 'contradicted'];
  /** The states a day holding a "no call" receipt is in, and the only ones. */
  const WITH_NO_CALL = ['no_call', 'contradicted'];
  const CLOSES_PER_DAY = 96;
  const DELIVERY_STATES = ['delivered', 'not_delivered', 'not_reported', 'unreadable'];
  const NOT_DELIVERED = ['no_recipients', 'send_failed'];
  const DAY_RE = /^\d{4}-\d{2}-\d{2}$/;
  const SEAL_RE = /^[0-9a-f]{64}$/;

  function fail(what) {
    throw new Error('v2.1 receipts unreadable: ' + what);
  }

  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function isTime(s) {
    return typeof s === 'string' && Number.isFinite(Date.parse(s));
  }

  function intOrNull(x) {
    return x === null || Number.isInteger(x);
  }

  /** A delivery object as the server writes it, or a throw. */
  function readDelivery(d, where) {
    if (!d || typeof d !== 'object' || DELIVERY_STATES.indexOf(d.state) < 0) fail(where + ' delivery');
    if (d.state === 'not_delivered' && NOT_DELIVERED.indexOf(d.reason) < 0) fail(where + ' delivery reason');
    if (d.state === 'delivered') {
      if (!intOrNull(d.first_after_s) || !intOrNull(d.last_after_s)) fail(where + ' delivery seconds');
      if ((d.first_after_s === null) !== (d.last_after_s === null)) fail(where + ' delivery seconds');
      if (d.first_after_s !== null && d.first_after_s > d.last_after_s) fail(where + ' delivery order');
      if (typeof d.partial !== 'boolean' || typeof d.unclocked !== 'boolean') fail(where + ' delivery flags');
      if (d.first_after_s === null && d.unclocked !== true) fail(where + ' delivery without a time');
    }
    return d;
  }

  function readReceipt(r, where) {
    if (!r || typeof r !== 'object') fail(where);
    if (r.kind !== 'v21_flip') fail(where + ' kind');
    if (typeof r.key !== 'string' || r.key !== 'v21:' + r.seal || !SEAL_RE.test(String(r.seal))) fail(where + ' seal');
    if (typeof r.base !== 'string' || !r.base || typeof r.symbol !== 'string' || !r.symbol) fail(where + ' market');
    if (!isTime(r.close_at) || !isTime(r.sealed_at)) fail(where + ' times');
    if (typeof r.locked !== 'boolean') fail(where + ' locked');
    if (r.locked ? r.seal_payload !== null : typeof r.seal_payload !== 'string') fail(where + ' payload');
    readDelivery(r.delivery, where);
    return r;
  }

  /** A day's "no call" receipt as the server writes it, or a throw. Everyone gets its payload. */
  function readNoCall(n, day, where) {
    if (!n || typeof n !== 'object' || n.kind !== 'v21_no_call') fail(where + ' kind');
    if (n.day !== day || n.key !== 'nocall:' + day) fail(where + ' day');
    if (!SEAL_RE.test(String(n.seal))) fail(where + ' seal');
    if (n.closes_read !== CLOSES_PER_DAY) fail(where + ' closes');
    if (!isTime(n.sealed_at)) fail(where + ' time');
    if (n.locked !== false || typeof n.seal_payload !== 'string') fail(where + ' payload');
    return n;
  }

  /** The list the server sent, read strictly: a throw for anything else. */
  function readView(doc) {
    if (!doc || typeof doc !== 'object') fail('not an object');
    if (!isTime(doc.as_of) || !DAY_RE.test(String(doc.today))) fail('as_of');
    if (typeof doc.member !== 'boolean') fail('member');
    if (!Array.isArray(doc.days) || doc.days.length < 1) fail('days');
    doc.days.forEach(function (day, i) {
      if (!day || !DAY_RE.test(String(day.day)) || DAY_STATES.indexOf(day.state) < 0) fail('day ' + i);
      if (!Array.isArray(day.receipts) || day.calls !== day.receipts.length) fail(day.day + ' receipts');
      if (day.state === 'calls' && day.receipts.length < 1) fail(day.day + ' calls without a receipt');
      if (['no_call', 'pending', 'no_record'].indexOf(day.state) >= 0 && day.receipts.length > 0) {
        fail(day.day + ' receipts on a day that has none');
      }
      if (day.state === 'open' && day.day !== doc.today) fail(day.day + ' open');
      if (day.day === doc.today && day.state !== 'open' && day.state !== 'contradicted') fail(day.day + ' today');
      if (day.no_call === undefined) fail(day.day + ' no_call');
      if ((day.no_call !== null) !== (WITH_NO_CALL.indexOf(day.state) >= 0)) fail(day.day + ' no_call state');
      if (day.no_call !== null) readNoCall(day.no_call, day.day, day.day + ' no call');
      day.receipts.forEach(function (r, j) { readReceipt(r, day.day + ' receipt ' + j); });
    });
    return doc;
  }

  function seconds(n) {
    return n + ' s';
  }

  /**
   * The sentence for one receipt's delivery. N s is Telegram's timestamp on
   * the message minus the seal's time; first and last are the earliest and
   * the latest chat.
   */
  function deliveryText(d) {
    if (!d || d.state === 'not_reported') return 'Delivery not reported.';
    if (d.state === 'unreadable') return 'The delivery report could not be read.';
    if (d.state === 'not_delivered') {
      return d.reason === 'no_recipients' ? 'Not delivered: no chat was watching.' : 'Not delivered: every send failed.';
    }
    let text;
    if (d.first_after_s === null) {
      text = 'Delivered. Telegram’s time on the message could not be read.';
    } else if (d.first_after_s < 0) {
      text = 'Delivered. Telegram stamped it ' + seconds(-d.first_after_s) + ' before the seal’s time, '
        + 'so the two clocks disagree by at least that much: the message carried the seal, so it came after it.';
    } else if (d.first_after_s === d.last_after_s) {
      text = 'Delivered ' + seconds(d.first_after_s) + ' after the seal.';
    } else {
      text = 'Delivered ' + d.first_after_s + '–' + seconds(d.last_after_s) + ' after the seal.';
    }
    if (d.first_after_s !== null && d.unclocked) text += ' Telegram’s time could not be read for every chat.';
    if (d.partial) text += ' Not every chat could be reached.';
    return text;
  }

  /** The side and the levels a member's payload holds, or null when it is not readable as v12. */
  function flipOf(receipt) {
    if (!receipt || typeof receipt.seal_payload !== 'string') return null;
    let p;
    try { p = JSON.parse(receipt.seal_payload); } catch (e) { return null; }
    if (!p || p.v !== 12 || p.kind !== 'v21_flip') return null;
    return p;
  }

  function clock(iso) {
    return iso.slice(11, 16) + ' UTC';
  }

  function level(x) {
    return x === null || x === undefined ? '—' : esc(x);
  }

  function receiptHtml(r) {
    const p = flipOf(r);
    const flip = p
      ? '<span class="rc-side">' + esc(String(p.from_side).toUpperCase()) + ' → <b>'
        + esc(String(p.side).toUpperCase()) + '</b></span> · close <code>' + level(p.close)
        + '</code> · stop ref <code>' + level(p.stop_ref) + '</code> · take-profit ref <code>'
        + level(p.take_profit_ref) + '</code>'
      : '<span class="tone-muted">Side and levels: signed-in members.</span>';
    return '<li class="rc-receipt" data-key="' + esc(r.key) + '">'
      + '<b>' + esc(r.base) + '</b> · 15m close ' + esc(clock(r.close_at)) + ' · ' + flip
      + '<br><span class="rc-delivery">' + esc(deliveryText(r.delivery)) + '</span>'
      + '<br><span class="rc-seal">Sealed ' + esc(r.sealed_at) + ' · <a href="/call/' + encodeURIComponent(r.key)
      + '"><code>' + esc(r.seal.slice(0, 16)) + '…</code></a></span>'
      + '</li>';
  }

  function dayLine(day) {
    if (day.state === 'open') {
      return day.calls
        ? 'Today, still open: ' + day.calls + ' call' + (day.calls === 1 ? '' : 's') + ' so far.'
        : 'Today, still open: no call yet.';
    }
    if (day.state === 'calls') return day.calls + ' call' + (day.calls === 1 ? '' : 's') + '.';
    if (day.state === 'no_call') {
      return 'No call. v2.1 read every market it announces at all 96 of the day’s closes and announced no flip, '
        + 'and that claim is sealed.';
    }
    if (day.state === 'pending') {
      return 'Over, and nothing is sealed for it yet. A day without a call is sealed the next day, '
        + 'from an hour after it ends, once no flip of it can still be sealed.';
    }
    if (day.state === 'contradicted') {
      return day.calls
        ? 'The records disagree: a “no call” is sealed for this day, and so are the calls below. '
          + 'Neither is taken as the day’s answer.'
        : 'The records disagree: this day’s “no call” was sealed outside the hours one is sealed in, '
          + 'so it is not taken as the day’s answer.';
    }
    return 'No record: neither a call nor a “no call” was sealed for this day, so nothing is claimed about it.';
  }

  function noCallHtml(n) {
    return '<p class="rc-seal">“No call” sealed ' + esc(n.sealed_at) + ' · <a href="/call/'
      + encodeURIComponent(n.key) + '"><code>' + esc(n.seal.slice(0, 16)) + '…</code></a></p>';
  }

  /** The page body for a view `readView` accepted. */
  function viewHtml(view) {
    const lock = view.member
      ? ''
      : '<p class="disc">The side and the levels of each flip are shown to signed-in members. '
        + 'Everyone sees the seal, so anyone can check later that it was not changed.</p>';
    return lock + view.days.map(function (day) {
      let tone = '';
      if (day.state === 'no_record' || day.state === 'pending') tone = ' tone-muted';
      else if (day.state === 'contradicted') tone = ' tone-warn';
      return '<section class="rc-day' + tone + '" data-day="' + esc(day.day) + '" data-state="' + esc(day.state) + '">'
        + '<h2>' + esc(day.day) + '</h2>'
        + '<p class="rc-day-line">' + esc(dayLine(day)) + '</p>'
        + (day.no_call ? noCallHtml(day.no_call) : '')
        + (day.receipts.length ? '<ul class="rc-list">' + day.receipts.map(receiptHtml).join('') + '</ul>' : '')
        + '</section>';
    }).join('');
  }

  return { readView, deliveryText, flipOf, viewHtml, DAY_STATES, DELIVERY_STATES };
}));
