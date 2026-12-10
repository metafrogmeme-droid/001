/**
 * THE PRICE LIST on /pricing, drawn from the bot's own reading (GET
 * /api/pricing, the bot gateway's /public/pricing, `stars.price_list`).
 *
 * The page carries no prices and no benefits of its own. A tier's price is
 * what /upgrade would charge for one period, what it adds is the bot's
 * `benefits` for a newcomer's role, and "on sale" is the list /upgrade issues
 * invoices from. A hand-written plans table is the defect the revenue review
 * found (docs/plans/REVENUE_REVIEW_2026-10.md, R-7).
 *
 * `readPriceList` throws on an answer it cannot read, so the page shows an
 * error state instead of a card with no price, a zero price, or a default
 * price. A price the bot could not read stays "unreadable" on its own card.
 *
 * A module rather than a closure in the page, so a test can drive it.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.PricingModel = api;
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const SOURCES = ['set', 'placeholder', 'unreadable'];
  const NOT_ON_SALE = ['payments_off', 'price_unreadable', 'adds_nothing'];
  const BOT_URL = 'https://t.me/HTRUNECLAW_bot';
  // Every link from /pricing into the bot opens it with this start payload,
  // so a visit is told apart from the page: the static "Open the RUNECLAW
  // bot" button in pricing.html carries the same URL (a test holds the two
  // equal), and the bot's /start reads ref_<code> on a first contact
  // (bot/formatters/share_invite.py, parse_start_payload).
  const PRICING_BOT_URL = BOT_URL + '?start=ref_web_pricing';
  const FIELDS = ['tier', 'name', 'stars', 'benefits', 'on_sale', 'not_on_sale'];

  function fail(what) {
    throw new Error('price list unreadable: ' + what);
  }

  function isWhole(n) {
    return typeof n === 'number' && Number.isInteger(n) && n > 0;
  }

  function isText(s) {
    return typeof s === 'string' && s.trim() !== '';
  }

  function readTier(row, i) {
    if (!row || typeof row !== 'object') fail('tier ' + i);
    if (!/^[a-z]+$/.test(String(row.tier))) fail('tier ' + i + ' name');
    if (!isText(row.name)) fail('tier ' + i + ' display name');
    if (row.stars !== null && !isWhole(row.stars)) fail(row.tier + ' price');
    if (!Array.isArray(row.benefits) || !row.benefits.every(isText)) fail(row.tier + ' benefits');
    if (typeof row.on_sale !== 'boolean') fail(row.tier + ' on_sale');
    if (row.on_sale) {
      // On sale is an invoice /upgrade would issue: a price, and no reason not to.
      if (!isWhole(row.stars) || row.not_on_sale !== null) fail(row.tier + ' on sale without a price');
    } else if (NOT_ON_SALE.indexOf(row.not_on_sale) < 0) {
      fail(row.tier + ' not on sale without a reason');
    }
    const out = {};
    FIELDS.forEach(function (k) { out[k] = row[k]; });
    out.benefits = row.benefits.slice();
    if (Object.prototype.hasOwnProperty.call(row, 'price_source')) {
      if (SOURCES.indexOf(row.price_source) < 0) fail(row.tier + ' price source');
      out.price_source = row.price_source;
    }
    return out;
  }

  /** The bot's answer, checked field by field. Throws when it cannot be read. */
  function readPriceList(doc) {
    if (!doc || typeof doc !== 'object' || Array.isArray(doc)) fail('not an object');
    if (doc.currency !== 'XTR') fail('currency');
    if (!isWhole(doc.period_days)) fail('period');
    if (typeof doc.payments_on !== 'boolean') fail('payments_on');
    if (!Array.isArray(doc.tiers) || doc.tiers.length === 0) fail('tiers');
    if (!Array.isArray(doc.never_sold) || !doc.never_sold.every(isText)) fail('never_sold');
    // The free trial /upgrade trial grants: whole days, or null for none. An
    // older bot sends no key, which is no trial. A trial is offered only while
    // payments are open, so one beside closed payments is not a reading.
    const trial = doc.trial_days === undefined ? null : doc.trial_days;
    if (trial !== null && !isWhole(trial)) fail('trial_days');
    if (trial !== null && doc.payments_on !== true) fail('trial while payments are off');
    const out = {
      currency: 'XTR',
      period_days: doc.period_days,
      payments_on: doc.payments_on,
      tiers: doc.tiers.map(readTier),
      never_sold: doc.never_sold.slice(),
      trial_days: trial,
    };
    if (doc.banner !== undefined) out.banner = String(doc.banner);
    return out;
  }

  /**
   * What a caller is served. `price_source` (set, placeholder, unreadable) is
   * the operator's: the public reads the price /upgrade charges, and a price
   * is a price whether or not the operator has replaced the placeholder yet.
   */
  function viewFor(list, opts) {
    const operator = !!(opts && opts.operator === true);
    const out = {
      currency: list.currency,
      period_days: list.period_days,
      payments_on: list.payments_on,
      tiers: list.tiers.map(function (row) {
        const r = {};
        FIELDS.forEach(function (k) { r[k] = row[k]; });
        r.benefits = row.benefits.slice();
        if (operator && row.price_source !== undefined) r.price_source = row.price_source;
        return r;
      }),
      never_sold: list.never_sold.slice(),
      trial_days: list.trial_days === undefined ? null : list.trial_days,
    };
    return out;
  }

  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function grouped(n) {
    return String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  }

  function joined(items) {
    if (items.length < 2) return items.join('');
    return items.slice(0, -1).join(', ') + ', and ' + items[items.length - 1];
  }

  function priceLine(row, days) {
    if (row.stars === null) {
      return '<p class="pricing-price tone-muted">Price unreadable</p>';
    }
    return '<p class="pricing-price"><span class="pricing-num">' + grouped(row.stars)
      + '</span> Telegram Stars <span class="pricing-per">for ' + days + ' days</span></p>';
  }

  function stateLine(row) {
    if (row.on_sale) return 'On sale in the bot now: send /upgrade.';
    if (row.not_on_sale === 'payments_off') return 'Not on sale: payments are not open yet.';
    if (row.not_on_sale === 'price_unreadable') return 'Not on sale: the price set for this plan cannot be read.';
    return 'Not on sale: ' + row.name + ' adds nothing over Basic on this bot right now.';
  }

  const PLACEHOLDER_NOTE = {
    placeholder: 'Operator note: this is the placeholder price. Set the real one with ',
    unreadable: 'Operator note: the price set cannot be read, so this plan is not sold. Fix ',
  };

  function operatorNote(row) {
    const head = PLACEHOLDER_NOTE[row.price_source];
    if (!head) return '';
    return '<p class="pricing-op" role="note">' + esc(head)
      + '<code>STARS_' + esc(row.tier.toUpperCase()) + '_PRICE</code> in the bot\'s environment.</p>';
  }

  function card(row, days) {
    const items = row.benefits.length
      ? '<ul class="pricing-adds">' + row.benefits.map(function (b) {
        return '<li>' + esc(b) + '</li>';
      }).join('') + '</ul>'
      : '<p class="pricing-adds tone-muted">Adds nothing over Basic on this bot right now.</p>';
    return '<article class="pricing-card' + (row.on_sale ? '' : ' tone-muted') + '" data-tier="'
      + esc(row.tier) + '">'
      + '<h2>' + esc(row.name) + '</h2>'
      + priceLine(row, days)
      + operatorNote(row)
      + '<p class="pricing-state">' + esc(stateLine(row)) + '</p>'
      + '<h3>Adds over Basic here</h3>' + items
      + '</article>';
  }

  /** The page body for a list `readPriceList` accepted. */
  function listHtml(list) {
    const open = list.payments_on
      ? 'Payments are open. Pay inside the Telegram bot with /upgrade.'
      : 'Payments are not open yet. Nothing can be bought today; the prices below are what /upgrade will charge when they open.';
    const trial = isWhole(list.trial_days)
      ? '<p class="pricing-open">New here? Try Pro free for ' + list.trial_days
        + ' days, once per member: send /upgrade trial in the bot.</p>'
      : '';
    return '<p class="pricing-open">' + esc(open) + '</p>' + trial
      + '<div class="pricing-grid">' + list.tiers.map(function (row) {
        return card(row, list.period_days);
      }).join('') + '</div>'
      + '<p class="pricing-never">Never sold: ' + esc(joined(list.never_sold)) + '.</p>'
      + '<p class="disc">Paid in Telegram Stars inside the Telegram bot (<a href="' + PRICING_BOT_URL
      + '" rel="noopener" target="_blank">the RUNECLAW bot</a>, send /upgrade). A period starts '
      + 'when the payment lands, and a second period of the same plan extends the first. '
      + 'Prices are set by the operator and can change; the bot checks the price again at checkout.</p>';
  }

  return { readPriceList, viewFor, listHtml, grouped, BOT_URL, PRICING_BOT_URL, NOT_ON_SALE, SOURCES };
}));
