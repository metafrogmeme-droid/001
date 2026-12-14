/**
 * Signals, in the dashboard's Account view: which signal sources reach this
 * member, on Telegram and by email. Telegram's `/signals settings` edits the
 * same rows; GET/PUT /api/signal-prefs (routes/signal_prefs.js) is the store.
 *
 * THE SERVER DECIDES, THIS PANEL ONLY ASKS. Switching email on is gated on
 * the server (the flag, a mail relay, a real and verified address, no
 * opt-out) and needs a confirmation link; switching anything off is never
 * gated. This file draws what the route answered and sends what a switch
 * names. After every tap, refused or not, the panel is redrawn from the store,
 * so what it shows is what is stored, never what was hoped for.
 *
 * UNREADABLE IS NEVER OFF. model() throws on a reply it cannot read, and the
 * dashboard's renderPanel paints that as an error with Retry. A switch drawn
 * from a failed read would say "Telegram on, email off" about a member whose
 * settings nobody read.
 *
 * ONE HOST, ITS OWN LISTENER (the js/account-security.js shape): no inline
 * handler, one click listener on the panel's host, `data-sp-act` dispatched
 * to ACTIONS by name.
 *
 * Served to the browser as `window.SignalPrefs`, and required by tests.
 */
(function (root) {
  'use strict';

  var API = '/api/signal-prefs';
  var STATES = { none: 1, waiting: 1, expired: 1, confirmed: 1 };

  // Every word the panel says, in English. The dictionary (js/i18n.js) holds
  // each key in every language; test/signal_prefs_panel.test.js checks the
  // English there is this English.
  var WORDS = {
    'asig.intro': 'Choose which signals reach you, on Telegram and by email.',
    'asig.nothing_placed': 'Signals are information. Nothing is placed for you.',
    'asig.col_source': 'Signal',
    'asig.col_tg': 'Telegram',
    'asig.col_email': 'Email',
    'asig.on': 'On',
    'asig.off': 'Off',
    'asig.paper': 'Paper test',
    'asig.unlinked': 'Telegram is not linked, so no signal reaches you there yet.',
    'asig.preview': 'Admin preview: signal email is not on for members yet. Only admins see the email switch.',
    'asig.r_off': 'Signal email is not on yet.',
    'asig.r_mail': 'This site cannot send signal email right now.',
    'asig.r_undeliverable': 'Your account has no address we can mail. Add a real email address first.',
    'asig.r_unverified': 'Verify your email address first.',
    'asig.r_opted_out': 'You turned off email from us, so signal email cannot be switched on.',
    'asig.r_other': 'Signal email is not available for your account.',
    'asig.e_waiting': 'We sent you a link to confirm signal email. Nothing is mailed until you open it.',
    'asig.e_expired': 'The confirmation link expired. Ask for a new one.',
    'asig.e_none': 'Signal email waits for a confirmation link. Ask for one.',
    'asig.e_confirmed': 'Signal email is confirmed for your address.',
    'asig.resend': 'Send a new link',
    'asig.saved': 'Saved.',
    'asig.sent': 'Saved. We sent you a link to confirm signal email.',
    'asig.not_sent': 'Saved, but the confirmation email did not go out. Ask for a new link.',
    'asig.link_sent': 'We sent you a new link.',
    'asig.link_not_sent': 'The email did not go out. Try again later.',
    'asig.too_many': 'Too many links asked for. Try again later.',
    'asig.not_saved': 'Not saved. Nothing changed.',
    'asig.unsure': 'We could not tell whether that worked. The panel shows what is stored now.',
  };

  // Why email cannot be switched on, by the route's reason code. The order
  // and the codes are routes/signal_prefs.js emailGate's; a code this table
  // does not know still gets a sentence.
  var REASON = {
    off: 'asig.r_off',
    signal_email_off: 'asig.r_off',
    mail_not_configured: 'asig.r_mail',
    no_unsubscribe_key: 'asig.r_mail',
    email_undeliverable: 'asig.r_undeliverable',
    email_unverified: 'asig.r_unverified',
    email_opted_out: 'asig.r_opted_out',
  };

  function unreadable() { return new Error('signal_prefs_unreadable'); }

  /**
   * The reading the panel draws, from GET /api/signal-prefs. Throws on any
   * reply it cannot read: a missing switch is not an "off" switch.
   */
  function model(data) {
    if (!data || typeof data !== 'object' || Array.isArray(data)) throw unreadable();
    if (!Array.isArray(data.sources)) throw unreadable();
    var sources = data.sources.map(function (s) {
      if (!s || typeof s.id !== 'string' || !s.id) throw unreadable();
      if (typeof s.telegram !== 'boolean' || typeof s.email !== 'boolean') throw unreadable();
      return {
        id: s.id,
        label: typeof s.label === 'string' && s.label ? s.label : s.id,
        paper: s.paper === true,
        telegram: s.telegram,
        email: s.email,
      };
    });
    var e = data.email;
    if (!e || typeof e !== 'object' || !STATES[e.state] || typeof e.available !== 'boolean') throw unreadable();
    if (typeof data.telegram_linked !== 'boolean') throw unreadable();
    return {
      sources: sources,
      email: {
        state: e.state,
        available: e.available,
        reason: e.available ? null : (typeof e.reason === 'string' ? e.reason : ''),
      },
      linked: data.telegram_linked,
      preview: data.preview === true,
      anyEmail: sources.some(function (s) { return s.email; }),
    };
  }

  function escape(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function words(T) {
    var t = T || function (k, en) { return en; };
    return function (k) { return t(k, WORDS[k]); };
  }

  // A switch shows its state and, when tapped, asks for the other one.
  function switchButton(w, source, channel, on) {
    var key = on ? 'asig.on' : 'asig.off';
    return '<button class="btn btn--sm' + (on ? ' btn--primary' : ' btn--ghost') + '" type="button"'
      + ' data-sp-act="set" data-sp-source="' + escape(source) + '" data-sp-channel="' + channel + '" data-sp-on="' + (on ? '0' : '1') + '"'
      + ' aria-pressed="' + (on ? 'true' : 'false') + '" data-i18n="' + key + '">' + escape(w(key)) + '</button>';
  }

  function line(w, key, cls) {
    return '<p class="small' + (cls ? ' ' + cls : '') + '" data-i18n="' + key + '">' + escape(w(key)) + '</p>';
  }

  /** The panel's markup for a model() reading. `T(key, en)` translates. */
  function html(m, T) {
    var w = words(T);
    var canOn = m.email.available;
    var out = '';
    if (m.preview) out += line(w, 'asig.preview', 'muted');
    out += line(w, 'asig.intro', 'muted');
    if (!m.linked) {
      out += '<p class="small"><span data-i18n="asig.unlinked">' + escape(w('asig.unlinked')) + '</span> '
        + '<a href="#account/atg" data-i18n="dd.cta_tg">' + escape((T || function (k, en) { return en; })('dd.cta_tg', 'Link Telegram')) + '</a></p>';
    }
    out += '<div class="tbl-wrap"><table class="tbl"><thead><tr>'
      + '<th data-i18n="asig.col_source">' + escape(w('asig.col_source')) + '</th>'
      + '<th data-i18n="asig.col_tg">' + escape(w('asig.col_tg')) + '</th>'
      + '<th data-i18n="asig.col_email">' + escape(w('asig.col_email')) + '</th>'
      + '</tr></thead><tbody>';
    m.sources.forEach(function (s) {
      var paper = s.paper ? ' <span class="badge" data-i18n="asig.paper">' + escape(w('asig.paper')) + '</span>' : '';
      // Email ON is offered only where the server would allow it; email OFF
      // is offered wherever it is on, whatever the gate says now.
      var email = (s.email || canOn) ? switchButton(w, s.id, 'email', s.email) : '<span class="muted">—</span>';
      out += '<tr><td>' + escape(s.label) + paper + '</td>'
        + '<td>' + switchButton(w, s.id, 'telegram', s.telegram) + '</td>'
        + '<td>' + email + '</td></tr>';
    });
    out += '</tbody></table></div>';
    if (!canOn) {
      out += line(w, REASON[m.email.reason] || 'asig.r_other', 'muted');
    } else if (m.anyEmail) {
      var st = m.email.state;
      out += line(w, 'asig.e_' + st, st === 'confirmed' ? 'muted' : '');
      if (st !== 'confirmed') {
        out += '<button class="btn btn--sm btn--ghost" type="button" data-sp-act="resend" data-i18n="asig.resend">'
          + escape(w('asig.resend')) + '</button>';
      }
    }
    out += '<p class="small" data-sp-msg aria-live="polite"></p>';
    out += line(w, 'asig.nothing_placed', 'muted');
    return out;
  }

  /**
   * The sentence after a tap. `r` is { status, ok, data }: status 0 is no
   * answer, ok with no data is an answer that did not parse, and either of
   * those or a 5xx leaves the outcome unknown. Chosen from the status and the
   * code, never from the server's own text.
   */
  function answer(kind, r, T) {
    var w = words(T);
    if (!r || r.status === 0) return w('asig.unsure');
    var d = r.data;
    if (r.ok) {
      if (!d || typeof d !== 'object') return w('asig.unsure');
      if (kind === 'resend') return w(d.confirmation === 'sent' ? 'asig.link_sent' : 'asig.link_not_sent');
      if (d.confirmation === 'sent') return w('asig.sent');
      if (d.confirmation === 'not_sent') return w('asig.not_sent');
      return w('asig.saved');
    }
    if (r.status === 429) return w('asig.too_many');
    // A server error can come after the write (the PUT reads the opt-in once
    // it has saved), so "nothing changed" would be a guess: say it is unknown,
    // over a panel redrawn from the store.
    if (r.status >= 500) return w('asig.unsure');
    var code = d && typeof d.error === 'string' ? d.error : '';
    if (r.status === 409) {
      if (code === 'already_confirmed') return w('asig.e_confirmed');
      if (REASON[code]) return w(REASON[code]);
    }
    return w('asig.not_saved');
  }

  /**
   * Bind the panel's switches inside `host`. `redraw()` re-reads the store and
   * redraws the panel (the dashboard passes its renderPanel call); `fetch` is
   * window.fetch. Returns the handler table so a test can see what a
   * `data-sp-act` name reaches.
   */
  function mount(host, opts) {
    var o = opts || {};
    var fetchImpl = o.fetch || root.fetch.bind(root);
    var T = o.T || function (k, en) { return en; };
    var authHeaders = o.authHeaders || function () { return {}; };
    var redraw = o.redraw || function () {};

    function call(method, path, body) {
      var headers = { 'Content-Type': 'application/json' };
      var extra = authHeaders() || {};
      Object.keys(extra).forEach(function (k) { headers[k] = extra[k]; });
      var init = { method: method, credentials: 'same-origin', headers: headers };
      if (root.AbortSignal && typeof root.AbortSignal.timeout === 'function') init.signal = root.AbortSignal.timeout(15000);
      if (body) init.body = JSON.stringify(body);
      return Promise.resolve()
        .then(function () { return fetchImpl(API + path, init); })
        .then(function (r) {
          return Promise.resolve()
            .then(function () { return r.json(); })
            .then(function (j) { return { status: r.status, ok: !!r.ok, data: j }; },
              function () { return { status: r.status, ok: !!r.ok, data: null }; });
        }, function () { return { status: 0, ok: false, data: null }; });
    }

    // Redraw from the store first, then say what happened: the message line
    // is part of the redrawn markup.
    function settle(kind, r) {
      var text = answer(kind, r, T);
      return Promise.resolve()
        .then(function () { return redraw(); })
        .catch(function () { /* renderPanel paints its own failure */ })
        .then(function () {
          var msg = host.querySelector('[data-sp-msg]');
          if (msg) msg.textContent = text;
        });
    }

    function set(el) {
      var source = el.getAttribute('data-sp-source');
      var channel = el.getAttribute('data-sp-channel');
      var on = el.getAttribute('data-sp-on');
      if (!source || (channel !== 'telegram' && channel !== 'email') || (on !== '0' && on !== '1')) return Promise.resolve();
      var change = { source: source };
      change[channel] = on === '1';
      el.disabled = true;
      return call('PUT', '', change).then(function (r) { return settle('set', r); });
    }

    function resend(el) {
      el.disabled = true;
      return call('POST', '/email/resend', null).then(function (r) { return settle('resend', r); });
    }

    var ACTIONS = { set: set, resend: resend };
    host.addEventListener('click', function (ev) {
      var el = ev.target && ev.target.closest ? ev.target.closest('[data-sp-act]') : null;
      if (!el || !host.contains(el)) return undefined;
      var name = el.getAttribute('data-sp-act');
      if (!Object.prototype.hasOwnProperty.call(ACTIONS, name)) return undefined;
      return ACTIONS[name](el);
    });
    return { actions: ACTIONS };
  }

  var api = { WORDS: WORDS, model: model, html: html, answer: answer, mount: mount, _escape: escape };
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.SignalPrefs = api;
})(typeof self !== 'undefined' ? self : this);
