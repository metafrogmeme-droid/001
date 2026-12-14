/**
 * RUNECLAW — what a panel says when the read did not succeed.
 *
 * Every dashboard panel that fails has said the same eight words —
 * "Couldn't load this panel." — under a Retry button, for every cause. On
 * 2026-08-18 that swallowed a diagnosis the bot had already made and sent:
 *
 *     HTTP 403 {"error":"not_allowlisted",
 *               "detail":"Not approved for this bot yet. Send /start to it in
 *                         Telegram — the operator gets a request..."}
 *
 * `routes/news.js` relayed it intact, `fetchJSON` parsed it, and `mustRead`
 * threw it away. The News radar told its owner it was broken while holding the
 * sentence that said what to do instead. Three more causes — the site not
 * configured for the bot at all (503), the gateway unreachable (502), and a
 * genuine crash — printed those same eight words, so nobody looking at the
 * screen could tell which of the four they had, and the Retry button could only
 * ever help with one of them.
 *
 * `renderPanel` ALREADY KNEW THIS. It special-cases 401 with its own copy and a
 * Sign in button, over a comment reading "Retry would loop forever against a
 * 401". The reasoning was right and was never extended to the other statuses
 * that are equally final. This module is that extension.
 *
 * A FIXED VOCABULARY, NOT A PASSTHROUGH. The upstream `detail` strings are
 * written for humans and would read well, and relaying them is still the wrong
 * shape: they are server text, untranslatable into the fourteen languages this
 * UI ships, and an error path is exactly where internal config leaks into a
 * user's screen. `/readyz` answers with a coarse code from a closed set for
 * this precise reason, and so does this — the CODE crosses the wire, the words
 * are chosen here.
 *
 * ANYTHING UNRECOGNISED FALLS BACK to the generic message and the Retry button.
 * A mapper that guesses at codes it does not know would invent a diagnosis,
 * which is the defect one level up from the one being fixed.
 *
 * Dual export: browser (window.PanelErrorModel) + Node (require) for tests.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.PanelErrorModel = api;
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  // action: what the panel offers underneath the sentence.
  //   'retry'  — the read could plausibly succeed next time
  //   'signin' — the session is the problem
  //   'none'   — nothing the reader does in this tab changes the answer, and a
  //              button that cannot work is worse than no button: it converts
  //              a clear refusal into a thing that looks intermittent.

  // "This site is not connected to the trading bot." One row, because it is one
  // claim: the website's `isConfigured()` refusal (a 503), or the bot's own
  // gateway switched off (its 403 `gateway_disabled`). It is the codeless 503's
  // sentence (BY_STATUS below) and the sentence of each code that names that
  // cause and nothing else.
  const BOT_UNLINKED = {
    key: 'dd.err_bot_unlinked', action: 'none', icon: 'icon-offline',
    fallback: 'This site is not connected to the trading bot — '
      + 'the operator needs to finish that setup.',
  };

  const BY_CODE = {
    not_allowlisted: {
      key: 'dd.err_not_approved', action: 'none', icon: 'icon-lock',
      fallback: 'Your account is not approved on the trading bot yet. '
        + 'Send /start to it in Telegram — the operator gets the request.',
    },
    not_authorized: {
      key: 'dd.err_not_registered', action: 'none', icon: 'icon-lock',
      fallback: 'Not registered on the trading bot yet. '
        + 'Send /start to it in Telegram to register.',
    },
    // The bot's gateway answering 403 that it is switched off (bot/web/
    // user_gateway.py, secret_middleware), passed on by lib/gateway.js's relay.
    gateway_disabled: BOT_UNLINKED,
    // The website's own `isConfigured()` refusal, where a route sends it with a
    // code rather than as prose: routes/admin.js and routes/controls.js
    // (gateway_unconfigured), routes/billing.js (bot_not_configured) and
    // routes/v21trade.js (gateway_not_configured). A 503 with an UNKNOWN code
    // is no longer read as this (see panelFailure), so a code that does mean
    // it needs its row here.
    gateway_unconfigured: BOT_UNLINKED,
    bot_not_configured: BOT_UNLINKED,
    gateway_not_configured: BOT_UNLINKED,
    signal_stream_unavailable: {
      key: 'dd.err_panel', action: 'retry', icon: 'icon-offline',
      fallback: 'The signal stream could not be read — try again in a moment.',
    },
    // The v2.1 board's door (routes/signals.js, GET /v21) answers 503 with
    // this code when the website could not read its saved scan, or holds a
    // reading this build cannot read. As with the row above, it is this
    // website's own read that failed and not a missing link to the bot, so it
    // must not fall to the 503 row below: the reader can try again.
    v21_unavailable: {
      key: 'dd.err_panel', action: 'retry', icon: 'icon-offline',
      fallback: 'The v2.1 reading could not be read — try again in a moment.',
    },
    // routes/signal_prefs.js answers 503 with this code when the website's own
    // store did not answer. The same case as the two rows above: not the bot,
    // and a retry can succeed.
    signal_prefs_unreadable: {
      key: 'dd.err_panel', action: 'retry', icon: 'icon-offline',
      fallback: 'Your signal settings could not be read — try again in a moment.',
    },
    admin_only: {
      key: 'dd.err_operator_only', action: 'none', icon: 'icon-lock',
      fallback: 'This panel is for the operator account only.',
    },
    operator_only: {
      key: 'dd.err_operator_only', action: 'none', icon: 'icon-lock',
      fallback: 'This panel is for the operator account only.',
    },
    // The 409 the credentials and controls POSTs answer for an account with
    // no Telegram link. No panel LOAD meets it today — both status GETs answer
    // 200 with `linked: false` and the panels read that field — so this row
    // is the vocabulary being complete for a code the server does send, not
    // a fix any loader reaches. 'none': a Retry cannot link an account, and
    // the sentence names the door instead.
    telegram_required: {
      key: 'dd.err_telegram_required', action: 'none', icon: 'icon-link',
      fallback: 'Live trading and exchange keys need a linked Telegram account — '
        + 'link it under Account → Telegram first. Paper trading works without it.',
    },
    // The website's OWN not-ready gate (server.js): until its database is
    // migrated, every /api/ route answers 503 {error: 'starting', reason} with
    // Retry-After. It fell to the 503 row below, so on 8 October the Account
    // page said "not connected to the trading bot" on five panels with no
    // Retry, about a bot that was answering in Telegram the same minute. It
    // is not the bot and it is not permanent: 'retry'.
    starting: {
      key: 'dd.err_starting', action: 'retry', icon: 'icon-offline',
      fallback: 'The website’s database is not ready yet, so this cannot be read. '
        + 'Try again in a minute.',
    },
    rate_limited: {
      key: 'dd.err_rate_limited', action: 'retry', icon: 'icon-offline',
      fallback: 'Too many requests just now — wait a moment and try again.',
    },
    // The server answered 2xx and the body did not parse. Minted by mustRead
    // rather than carried over the wire — codeOf reads `data.error`, and the
    // whole point of this case is that there is no data to read it from.
    //
    // It earns its own key rather than falling to GENERIC, and the reason is
    // structural: renderPanel treats GENERIC as "unnamed" and lets a panel's
    // own opts.errorText outrank it, so this would surface as "Market data
    // unavailable" on the market panels — a diagnosis, about the wrong thing.
    //
    // 'retry', per this file's own vocabulary: a truncated body or a proxy
    // interstitial plausibly succeeds next time. The code buys a truer
    // sentence, not a claim that the condition is permanent.
    unreadable_body: {
      key: 'dd.err_unreadable_body', action: 'retry', icon: 'icon-offline',
      fallback: 'The server answered, but the reply couldn’t be read — try again in a moment.',
    },
  };

  // Status-derived, for the causes that carry no code of their own. A 503 with
  // no code is the website's own `isConfigured()` refusal, which most routes
  // send as prose (`{error: 'Not configured'}`, which codeOf reads as no
  // code): it never reached the bot, so no amount of retrying changes it and
  // the operator is the one who can.
  //
  // A 503 WITH A CODE IS SOMETHING ELSE, and this row used to answer it too.
  // Most routes that send one are saying their own read failed:
  // `signal_stats_unavailable` (the website's signals table),
  // `v21_90m_unavailable` (its held 90m reading), `auth_unavailable`
  // (authMiddleware's session check, in front of every signed-in panel). Each
  // fell here and printed "not connected to the trading bot" with no Retry,
  // a cause nobody had measured. Three such codes had been given rows one at a
  // time (`starting`, `signal_stream_unavailable`, `v21_unavailable`) and the
  // next route repeated the defect each time. So a 503 whose code is not in
  // BY_CODE falls to GENERIC, as every other unrecognised code does, and a
  // code that really means "not linked" has its row above.
  // app/test/a_coded_503_is_not_the_bot_unlinked.test.js lists every 503 code
  // the website sends and where each lands.
  const BY_STATUS = {
    401: {
      key: 'dd.session_expired', action: 'signin', icon: 'icon-offline',
      fallback: 'Your session expired — sign in again to see this.',
    },
    503: BOT_UNLINKED,
  };

  // The status rows that answer only a failure carrying no code. A 401 is a
  // session the reader must renew whatever code came with it.
  const CODELESS_ONLY = { 503: true };

  const GENERIC = {
    key: 'dd.err_panel', action: 'retry', icon: 'icon-offline',
    fallback: 'Couldn’t load this panel.',
  };

  // A NEW INSTANCE STARTING IS NOT A FAULT, AND THE PANEL WAITS IT OUT ITSELF
  // (2026-10-15: a dashboard with "the website's database is not ready yet"
  // on every panel and a Retry under each). The gate's `starting` refusal with
  // reason 'starting' means this instance has not finished its first check;
  // the next call reaches it ready, or reaches an instance that is. So the
  // panel says it is starting and tries again by itself on this schedule,
  // about half a minute in all, then stops and offers Retry with the plain
  // sentence above. A db_* reason is a database that is failing, the same on
  // every instance: no automatic retries, the sentence and Retry at once.
  const STARTING_RETRY_MS = [2000, 4000, 8000, 16000];
  const STARTING_AUTO = {
    key: 'dd.err_starting_auto', action: 'retry', icon: 'icon-offline',
    fallback: 'The website is starting up. This panel will try again by itself in a moment.',
  };

  /**
   * When a failed panel should try again by itself: the wait in ms, or null.
   * @param {{code?: string, reason?: string}} err
   * @param {number} tries  automatic retries this panel has already made
   */
  function autoRetryDelay(err, tries) {
    if (!err || err.code !== 'starting' || err.reason !== 'starting') return null;
    const n = Number.isInteger(tries) && tries >= 0 ? tries : 0;
    return n < STARTING_RETRY_MS.length ? STARTING_RETRY_MS[n] : null;
  }

  /**
   * @param {{status?: number, code?: string}} err
   * @returns {{key: string, fallback: string, action: string, icon: string}}
   */
  function panelFailure(err) {
    const code = err && typeof err.code === 'string' ? err.code : '';
    // The code wins over the status: one 403 means "not approved for this bot"
    // and another means "operator only", and they need different sentences.
    if (Object.prototype.hasOwnProperty.call(BY_CODE, code)) return BY_CODE[code];
    const status = err && Number(err.status);
    if (status && Object.prototype.hasOwnProperty.call(BY_STATUS, status)) {
      // A code this file does not know is not evidence for the status row's
      // cause: it names some other one, which the generic sentence does not guess.
      if (code && Object.prototype.hasOwnProperty.call(CODELESS_ONLY, status)) return GENERIC;
      return BY_STATUS[status];
    }
    return GENERIC;
  }

  /** The reason code an upstream JSON body carried, or '' when it carried none. */
  function codeOf(data) {
    if (!data || typeof data !== 'object') return '';
    const e = data.error;
    // Only a CODE, never prose. `{error: "News radar unavailable"}` is a
    // sentence some route wrote, not a member of any vocabulary, and treating
    // it as a key would silently miss forever.
    return typeof e === 'string' && /^[a-z][a-z0-9_]{2,39}$/.test(e) ? e : '';
  }

  /**
   * The coarse reason the website's not-ready gate sent with `starting`, or ''.
   * Read only for that code: it is lib/readiness.js's closed vocabulary.
   */
  function reasonOf(data) {
    if (codeOf(data) !== 'starting') return '';
    const r = data.reason;
    return typeof r === 'string' && /^[a-z][a-z_]{2,23}$/.test(r) ? r : '';
  }

  return {
    panelFailure, codeOf, reasonOf, autoRetryDelay,
    BY_CODE, BY_STATUS, CODELESS_ONLY, BOT_UNLINKED, GENERIC, STARTING_AUTO, STARTING_RETRY_MS,
  };
}));
