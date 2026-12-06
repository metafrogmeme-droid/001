'use strict';
/**
 * The admin v2.1 trading page.
 *
 * It prints what the bot said, as text. It can ask for a status, ask for a
 * ticket, and throw the kill switch. It cannot place, close or release
 * anything: a ticket asked for here goes to the admin's Telegram chat, and
 * the tap there is the OK.
 *
 * A failed request is never drawn as an empty answer. No answer at all is
 * said as that, because after it the page does not know whether the ask
 * arrived.
 */
(function (root, factory) {
  var api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (typeof document !== 'undefined') api.boot();
}(typeof window !== 'undefined' ? window : null, function () {
  var UNREAD = 'The bot answered, and its answer could not be read.';
  var KINDS = { off: true, blocked: true, needs_ok: true, done: true };
  var NOT_AN_ADMIN = { admin_only: true, no_permission: true, not_authorized: true, not_allowlisted: true };

  /** A 200 from the bot: its own words, or that they could not be read. */
  function answerView(body) {
    var readable = body && typeof body === 'object' && typeof body.text === 'string'
      && body.text.length > 0 && KINDS[body.state] === true;
    if (!readable) return { text: UNREAD, muted: true };
    return { text: body.text, muted: body.state === 'off' };
  }

  function noAnswer(what) {
    if (what === 'ticket') {
      return 'The bot did not answer. If a ticket arrived in your Telegram chat it is real. '
        + 'If none did, ask again.';
    }
    if (what === 'kill') {
      return 'The bot did not answer, so it is not known whether the kill switch was thrown. '
        + 'Press it again, or send /v21trade kill in Telegram.';
    }
    return 'The bot did not answer. Your status is not known right now.';
  }

  /** Anything that is not a 200: said in this page's words, by what was asked. */
  function refusalLine(status, body, what) {
    var code = body && typeof body.error === 'string' ? body.error : '';
    if (status === 0 || status === 502 || status === 504) return noAnswer(what);
    if (status === 401) return 'You are signed out. Sign in and open this page again.';
    if (status === 404) return 'This page is off, or it is not yours.';
    if (status === 429) return 'Too many requests. Wait a minute and try again.';
    if (status === 400 && code === 'market_required') return 'Type a market first, for example BTC.';
    if (status === 403 && code === 'telegram_link_required') {
      return 'This account has no linked Telegram id. The bot knows an admin by their Telegram id, '
        + 'so link Telegram first.';
    }
    if (status === 403 && code === 'identity_mismatch') {
      return 'This account is not linked to that Telegram identity. Link it again and retry.';
    }
    if (status === 403 && NOT_AN_ADMIN[code] === true) {
      return 'The bot does not list you as an admin for this path.';
    }
    if (status === 403) return 'The bot refused this request.';
    if (status === 503 && code === 'gateway_not_configured') {
      return 'This website is not connected to the bot.';
    }
    if (status === 503 && code === 'auth_unavailable') {
      return 'Your sign-in could not be checked just now. Nothing was asked.';
    }
    return 'The request failed and its answer could not be read.';
  }

  /** What a ticket ask sends, or null when there is no market to ask about. */
  function ticketPayload(market, close) {
    if (typeof market !== 'string') return null;
    var text = market.trim();
    if (text.length === 0) return null;
    return { market: text, close: close === true };
  }

  function show(id, text, muted) {
    var node = document.getElementById(id);
    if (!node) return;
    node.textContent = text;
    node.className = muted ? 'out muted' : 'out';
  }

  function busy(ids, on) {
    for (var i = 0; i < ids.length; i++) {
      var node = document.getElementById(ids[i]);
      if (node) node.disabled = on;
    }
  }

  /** {status, body}. A request that never got an answer is status 0, not an empty success. */
  function request(method, url, payload, ms) {
    var opts = { method: method, headers: {} };
    if (payload !== undefined) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(payload);
    }
    try { opts.signal = AbortSignal.timeout(ms); } catch (e) { /* no timer here */ }
    return fetch(url, opts).then(function (res) {
      return res.json().then(
        function (body) { return { status: res.status, body: body }; },
        function () { return { status: res.status, body: null }; }
      );
    }).catch(function () {
      return { status: 0, body: null };
    });
  }

  function print(id, what, reply) {
    if (reply.status === 200) {
      var view = answerView(reply.body);
      show(id, view.text, view.muted);
      return;
    }
    show(id, refusalLine(reply.status, reply.body, what), true);
  }

  function loadStatus() {
    busy(['v21t-refresh'], true);
    return request('GET', '/api/v21trade/status', undefined, 20000).then(function (reply) {
      print('v21t-status', 'status', reply);
      busy(['v21t-refresh'], false);
    });
  }

  function askTicket(close) {
    var input = document.getElementById('v21t-market');
    var payload = ticketPayload(input ? input.value : '', close);
    if (payload === null) {
      show('v21t-ticket', refusalLine(400, { error: 'market_required' }, 'ticket'), true);
      return Promise.resolve();
    }
    var buttons = ['v21t-entry', 'v21t-close'];
    busy(buttons, true);
    show('v21t-ticket', 'Asking the bot.', true);
    return request('POST', '/api/v21trade/ticket', payload, 40000).then(function (reply) {
      print('v21t-ticket', 'ticket', reply);
      busy(buttons, false);
      return loadStatus();
    });
  }

  function throwKill() {
    busy(['v21t-kill'], true);
    show('v21t-kill-out', 'Asking the bot.', true);
    return request('POST', '/api/v21trade/kill', {}, 20000).then(function (reply) {
      print('v21t-kill-out', 'kill', reply);
      busy(['v21t-kill'], false);
      return loadStatus();
    });
  }

  function on(id, fn) {
    var node = document.getElementById(id);
    if (node) node.addEventListener('click', fn);
  }

  function boot() {
    show('v21t-status', 'Reading your status.', true);
    on('v21t-refresh', function () { loadStatus(); });
    on('v21t-entry', function () { askTicket(false); });
    on('v21t-close', function () { askTicket(true); });
    on('v21t-kill', function () { throwKill(); });
    loadStatus();
  }

  return {
    UNREAD: UNREAD,
    answerView: answerView,
    refusalLine: refusalLine,
    ticketPayload: ticketPayload,
    boot: boot,
  };
}));
