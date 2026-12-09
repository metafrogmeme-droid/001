/**
 * Account settings that used to sit on the public homepage: password, two-
 * factor sign-in, linked sign-ins and account deletion. They live under
 * Account in the dashboard now (owner's homepage plan, 9 December 2026), and
 * the homepage's account card links here.
 *
 * MOVED, NOT REWRITTEN. The forms, their ids, their messages and the server
 * routes they call are the ones the homepage had; only the host changed. The
 * server re-checks everything (the password, the 2FA code, the typed DELETE),
 * so nothing in this file is a gate: it collects and reports.
 *
 * ONE HOST, ITS OWN LISTENER. The homepage dispatched `data-act` clicks
 * through a page-wide allowlist (CSP: no inline handlers). Here the panel
 * binds one listener on its own host and dispatches `data-as-act` to the
 * functions below by name, so a click on the panel can reach only them.
 *
 * Served to the browser as `window.AccountSecurity`, and required by tests.
 */
(function (root) {
  'use strict';

  var API = '/api';

  // What the panel says about where THIS account's seed is stored. Pure and
  // named so it can be driven with each of the four readings.
  //
  // STRICTLY false. `null` means no secret is stored and `undefined` means the
  // server did not say; neither of those is "your seed is in the clear", and
  // painting that warning from an absent reading would be the same defect one
  // level up from the one it warns about. Silence for the sealed case too: an
  // "encrypted ✓" badge earns nothing and trains people past the line that does.
  function tfaAtRestNote(encryptedAtRest) {
    return encryptedAtRest === false
      ? 'Your authenticator seed is stored unencrypted on this deployment. '
        + 'Disabling and re-enrolling 2FA will store it encrypted.'
      : '';
  }

  function identity(s) { return s; }
  function escape(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  /** The panel's markup. `T(key, en)` translates; English is the fallback. */
  function html(T) {
    var t = T || function (k, en) { return en; };
    var e = function (k, en) { return escape(t(k, en)); };
    return ''
      + '<div id="pw-box">'
      +   '<h3 class="as-h" id="pw-title" data-i18n="acc.pw_title">' + e('acc.pw_title', 'Change password') + '</h3>'
      +   '<div class="field" id="pw-current-field"><label for="pw-current" data-i18n="acc.pw_current">' + e('acc.pw_current', 'Current password') + '</label><input class="input" type="password" id="pw-current" autocomplete="current-password"></div>'
      +   '<div class="field"><label for="pw-new" data-i18n="acc.pw_new">' + e('acc.pw_new', 'New password') + '</label><input class="input" type="password" id="pw-new" placeholder="' + e('auth.pass_min_ph', 'Min 10 characters') + '" autocomplete="new-password"></div>'
      +   '<div class="field"><label for="pw-new2" data-i18n="acc.pw_confirm">' + e('acc.pw_confirm', 'Confirm new password') + '</label><input class="input" type="password" id="pw-new2" autocomplete="new-password"></div>'
      +   '<div class="form-err small" id="pw-msg" aria-live="polite"></div>'
      +   '<button class="btn btn--sm" type="button" data-as-act="doChangePassword" data-i18n="acc.pw_update">' + e('acc.pw_update', 'Update password') + '</button>'
      + '</div>'
      + '<div id="tfa-box" class="mt-4">'
      +   '<h3 class="as-h" data-i18n="acc.tfa">' + e('acc.tfa', 'Two-factor authentication') + '</h3>'
      +   '<p class="muted small" id="tfa-state" data-i18n="acc.tfa_checking">' + e('acc.tfa_checking', 'Checking…') + '</p>'
      +   '<div id="tfa-off" class="hidden">'
      +     '<p class="muted small" data-i18n="acc.tfa_off_body">' + e('acc.tfa_off_body', 'Protect your account (and your linked exchange keys) with an authenticator app.') + '</p>'
      +     '<button class="btn btn--sm mt-2" type="button" data-as-act="tfaSetup" data-i18n="acc.tfa_enable">' + e('acc.tfa_enable', 'Enable 2FA') + '</button>'
      +   '</div>'
      +   '<div id="tfa-pending" class="hidden">'
      +     '<p class="small" data-i18n="acc.tfa_step1">' + e('acc.tfa_step1', '1. Add this secret to your authenticator app (Google Authenticator, Aegis, 1Password…):') + '</p>'
      +     '<div class="token-display" id="tfa-secret" data-as-act="copySelf" title="Click to copy"></div>'
      +     '<p class="small mt-2" data-i18n="acc.tfa_step2">' + e('acc.tfa_step2', '2. Enter the 6-digit code it shows to confirm:') + '</p>'
      +     '<div class="field"><label class="visually-hidden" for="tfa-code" data-i18n="a11y.tfa_code">' + e('a11y.tfa_code', 'Six-digit code from your authenticator app') + '</label><input class="input" type="text" id="tfa-code" placeholder="123456" inputmode="numeric" autocomplete="one-time-code"></div>'
      +     '<button class="btn btn--primary btn--sm" type="button" data-as-act="tfaEnable" data-i18n="acc.tfa_confirm">' + e('acc.tfa_confirm', 'Confirm & enable') + '</button>'
      +   '</div>'
      +   '<div id="tfa-on" class="hidden">'
      +     '<p class="small"><span data-i18n-html="acc.tfa_on">' + t('acc.tfa_on', '2FA is <b>enabled</b>.') + '</span> <span class="muted" id="tfa-backups"></span></p>'
      +     '<p class="small hidden" id="tfa-at-rest" style="color:var(--text-2)"></p>'
      +     '<div class="field mt-2"><label class="visually-hidden" for="tfa-disable-code" data-i18n="a11y.tfa_disable">' + e('a11y.tfa_disable', 'Current authenticator code or a backup code') + '</label><input class="input" type="text" id="tfa-disable-code" placeholder="' + e('acc.tfa_ph_disable', 'Current code or backup code') + '" autocomplete="one-time-code"></div>'
      +     '<button class="btn btn--ghost btn--sm" type="button" data-as-act="tfaDisable" data-i18n="acc.tfa_disable">' + e('acc.tfa_disable', 'Disable 2FA') + '</button>'
      +   '</div>'
      +   '<div id="tfa-codes" class="hidden mt-2"></div>'
      +   '<div class="form-err small" id="tfa-msg" aria-live="polite"></div>'
      + '</div>'
      + '<div id="link-social" class="hidden mt-4">'
      +   '<h3 class="as-h" data-i18n="acc.link_social">' + e('acc.link_social', 'Link social accounts') + '</h3>'
      +   '<p class="muted small" data-i18n="acc.link_social_body">' + e('acc.link_social_body', 'Connect another way to sign in. You\'ll stay the same account.') + '</p>'
      +   '<div id="link-social-btns" style="display:flex;flex-direction:column;gap:8px;margin-top:var(--s2)"></div>'
      + '</div>'
      + '<div id="del-box" class="mt-4">'
      +   '<h3 class="as-h" data-i18n="acc.del_title">' + e('acc.del_title', 'Delete account') + '</h3>'
      +   '<p class="muted small" data-i18n="acc.del_lead">' + e('acc.del_lead', 'Erases your account here and everything the trading bot holds for you, including any exchange API keys. It cannot be undone.') + '</p>'
      +   '<button class="btn btn--ghost btn--sm mt-2" type="button" id="del-open" data-as-act="delOpen" data-i18n="acc.del_open">' + e('acc.del_open', 'Delete my account…') + '</button>'
      +   '<div id="del-form" class="hidden mt-2">'
      +     '<div class="field" id="del-pw-field"><label class="visually-hidden" for="del-pw" data-i18n="a11y.del_pw">' + e('a11y.del_pw', 'Your password') + '</label><input class="input" type="password" id="del-pw" placeholder="' + e('acc.del_ph_pw', 'Your password') + '" autocomplete="current-password"></div>'
      +     '<div class="field mt-2 hidden" id="del-code-field"><label class="visually-hidden" for="del-code" data-i18n="a11y.del_code">' + e('a11y.del_code', 'Authenticator code') + '</label><input class="input" type="text" id="del-code" placeholder="' + e('acc.del_ph_code', 'Authenticator code') + '" inputmode="numeric" autocomplete="one-time-code"></div>'
      +     '<div class="field mt-2"><label class="visually-hidden" for="del-confirm" data-i18n="a11y.del_confirm">' + e('a11y.del_confirm', 'Type DELETE to confirm') + '</label><input class="input" type="text" id="del-confirm" placeholder="' + e('acc.del_ph_confirm', 'Type DELETE to confirm') + '" autocomplete="off"></div>'
      +     '<button class="btn btn--ghost btn--sm mt-2" type="button" data-as-act="delGo" data-i18n="acc.del_go">' + e('acc.del_go', 'Permanently delete') + '</button>'
      +     '<button class="btn btn--ghost btn--sm mt-2" type="button" data-as-act="delCancel" data-i18n="acc.del_cancel">' + e('acc.del_cancel', 'Cancel') + '</button>'
      +   '</div>'
      +   '<div class="form-err small" id="del-msg" aria-live="polite"></div>'
      + '</div>';
  }

  /**
   * Bind the panel inside `host`. `doc` is the document the ids live in;
   * `fetchImpl` is window.fetch. Returns the handler table so a test can see
   * what a `data-as-act` name reaches.
   */
  function mount(host, opts) {
    var o = opts || {};
    var doc = o.document || host.ownerDocument || root.document;
    var fetchImpl = o.fetch || root.fetch.bind(root);
    var T = o.T || function (k, en) { return en; };
    var me = o.me || {};
    var oauthProviders = o.oauthProviders || [];
    var location = o.location || root.location;
    // The session travels as a cookie; a session from before the cookie still
    // carries a bearer token, which app.js's RC.authHeaders() supplies.
    var authHeaders = o.authHeaders || function () { return {}; };

    function $(id) { return doc.getElementById(id); }
    function setErr(id, msg) { var el = $(id); if (el) el.textContent = msg; }
    function call(path, body, method) {
      var headers = { 'Content-Type': 'application/json' };
      var extra = authHeaders() || {};
      Object.keys(extra).forEach(function (k) { headers[k] = extra[k]; });
      var init = { method: method || 'POST', credentials: 'same-origin', headers: headers };
      // A deadline, so a hung request ends in the failure message below
      // rather than a button that never answers.
      if (root.AbortSignal && typeof root.AbortSignal.timeout === 'function') init.signal = root.AbortSignal.timeout(15000);
      if (body) init.body = JSON.stringify(body);
      return fetchImpl(API + path, init)
        .then(function (r) { return r.json(); })
        // A reply that is not JSON, or no reply, is not a success: say so
        // rather than reading `undefined` as "no error".
        .catch(function (err) { return { error: 'The request failed (' + ((err && err.name) || 'Error') + ').' }; });
    }

    // Password box: OAuth-only accounts SET a password (no current field).
    function renderPassword() {
      if (me.has_password === false) {
        $('pw-title').textContent = T('acc.pw_set', 'Set a password');
        $('pw-current-field').classList.add('hidden');
      } else {
        $('pw-title').textContent = T('acc.pw_title', 'Change password');
        $('pw-current-field').classList.remove('hidden');
      }
    }

    // ── Two-factor auth ──
    function tfaShow(state) {
      ['tfa-off', 'tfa-pending', 'tfa-on'].forEach(function (id) {
        $(id).classList.toggle('hidden', id !== 'tfa-' + state);
      });
    }
    function tfaRefresh() {
      return call('/auth/2fa/status', null, 'GET').then(function (s) {
        if (!s || s.error || typeof s.enabled !== 'boolean') {
          // Unread is not "off": an enrol button over an account that may
          // already have 2FA would invite a second enrolment.
          $('tfa-state').textContent = '2FA status unavailable.';
          return;
        }
        $('tfa-state').textContent = '';
        if (s.enabled) {
          tfaShow('on');
          $('tfa-backups').textContent = s.backup_codes_remaining != null ? s.backup_codes_remaining + ' backup codes left.' : '';
          var ar = $('tfa-at-rest');
          var note = tfaAtRestNote(s.encrypted_at_rest);
          ar.textContent = note;
          ar.classList.toggle('hidden', !note);
        } else {
          tfaShow('off');
        }
      });
    }
    function tfaSetup() {
      setErr('tfa-msg', '');
      return call('/auth/2fa/setup', {}).then(function (r) {
        if (r.error) { setErr('tfa-msg', r.error); return; }
        $('tfa-secret').textContent = r.secret;
        tfaShow('pending');
      });
    }
    function tfaEnable() {
      setErr('tfa-msg', '');
      var code = $('tfa-code').value.trim();
      if (!code) { setErr('tfa-msg', 'Enter the 6-digit code from your app.'); return Promise.resolve(); }
      return call('/auth/2fa/enable', { code: code }).then(function (r) {
        if (r.error) { setErr('tfa-msg', r.error); return; }
        var box = $('tfa-codes');
        box.classList.remove('hidden');
        box.innerHTML = '<p class="small"><b>Backup codes — save them now, shown once:</b></p>'
          + '<div class="token-display" style="text-align:left;line-height:1.8"></div>';
        box.querySelector('.token-display').textContent = (r.backup_codes || []).join('   ');
        return tfaRefresh();
      });
    }
    function tfaDisable() {
      setErr('tfa-msg', '');
      var code = $('tfa-disable-code').value.trim();
      if (!code) { setErr('tfa-msg', 'A current code (or backup code) is required.'); return Promise.resolve(); }
      return call('/auth/2fa/disable', { code: code }).then(function (r) {
        if (r.error) { setErr('tfa-msg', r.error); return; }
        $('tfa-codes').classList.add('hidden');
        return tfaRefresh();
      });
    }

    function doChangePassword() {
      setErr('pw-msg', '');
      var cur = $('pw-current').value;
      var nw = $('pw-new').value;
      var nw2 = $('pw-new2').value;
      if (nw.length < 10) { setErr('pw-msg', 'New password must be at least 10 characters.'); return Promise.resolve(); }
      if (nw !== nw2) { setErr('pw-msg', 'New passwords do not match.'); return Promise.resolve(); }
      return call('/auth/change-password', { current_password: cur, new_password: nw }).then(function (res) {
        if (res.error) { setErr('pw-msg', res.error); return; }
        setErr('pw-msg', '✓ Password updated.');
        $('pw-current').value = ''; $('pw-new').value = ''; $('pw-new2').value = '';
        me.has_password = true;
        renderPassword();
      });
    }

    // ── Delete account ──
    //
    // THE SERVER DECIDES, THIS FORM ONLY COLLECTS. The password, the 2FA code and
    // the typed phrase are all re-checked server-side; nothing here is a gate.
    // The 2FA field is shown when the account has 2FA enrolled, and hiding it is a
    // convenience — an account with 2FA that somehow never saw the field still
    // gets a 401 asking for a code rather than a deletion.
    function delOpen() {
      $('del-form').classList.remove('hidden');
      $('del-open').classList.add('hidden');
      setErr('del-msg', '');
      // Reuse what the 2FA box already knows rather than asking again.
      var on = $('tfa-on');
      if (on && !on.classList.contains('hidden')) $('del-code-field').classList.remove('hidden');
      // A password-less account (OAuth / wallet / Telegram) has none to re-enter.
      if ($('pw-current-field').classList.contains('hidden')) $('del-pw-field').classList.add('hidden');
    }
    function delCancel() {
      $('del-form').classList.add('hidden');
      $('del-open').classList.remove('hidden');
      $('del-pw').value = '';
      $('del-code').value = '';
      $('del-confirm').value = '';
      setErr('del-msg', '');
    }
    function delGo() {
      setErr('del-msg', '');
      var confirm = $('del-confirm').value;
      if (confirm.trim().toUpperCase() !== 'DELETE') {
        setErr('del-msg', 'Type DELETE in the last box to confirm.'); return Promise.resolve();
      }
      setErr('del-msg', 'Deleting…');
      return call('/auth/account', {
        password: $('del-pw').value,
        totp_code: $('del-code').value,
        confirm: confirm,
      }, 'DELETE').then(function (res) {
        // The error text is the SERVER'S, verbatim. A 502 here means the bot did not
        // confirm and NOTHING was deleted anywhere, and a 500 with partial:true means
        // some of it was — three different outcomes that must not be flattened into
        // one "something went wrong".
        if (res.error) { setErr('del-msg', res.error); return; }
        if (!res.deleted) { setErr('del-msg', 'The server did not confirm the deletion. Nothing has been changed.'); return; }
        try { root.localStorage && root.localStorage.removeItem('rc_session'); } catch (e) { /* private mode */ }
        doc.body.innerHTML = '<main class="wrap" style="padding:var(--s6) var(--s3)">'
          + '<h1 style="font-size:var(--fs-xl)">Your account has been deleted.</h1>'
          + '<p class="muted mt-2">' + escape(res.note || '') + '</p>'
          + '<p class="mt-4"><a class="btn btn--ghost btn--sm" href="/">Back to the homepage</a></p></main>';
      });
    }

    // ── Linked sign-ins ──
    // Redirect providers (Discord, X, Pi): mint a one-time link key first so
    // the callback attaches the identity to THIS account instead of creating
    // a new one. Shown only when the server names a provider.
    function linkedSignins() {
      var wrap = $('link-social');
      var box = $('link-social-btns');
      if (!oauthProviders.length) { wrap.classList.add('hidden'); return; }
      wrap.classList.remove('hidden');
      box.innerHTML = '';
      oauthProviders.forEach(function (p) {
        if (!/^[a-z0-9]+$/.test(String(p))) return;
        var b = doc.createElement('button');
        b.type = 'button';
        b.className = 'btn btn--sm btn-block';
        b.textContent = 'Link ' + p.charAt(0).toUpperCase() + p.slice(1);
        b.setAttribute('data-as-act', 'oauthLink');
        b.setAttribute('data-as-arg', p);
        box.appendChild(b);
      });
    }
    function oauthLink(provider) {
      return call('/auth/oauth-link-token', {}).then(function (r) {
        if (r && r.link_key) location.href = API + '/auth/oauth/' + provider + '/start?link=' + encodeURIComponent(r.link_key);
      });
    }

    function copySelf(el) {
      if (root.navigator && root.navigator.clipboard) root.navigator.clipboard.writeText(el.textContent);
    }

    var ACTIONS = {
      doChangePassword: doChangePassword, tfaSetup: tfaSetup, tfaEnable: tfaEnable, tfaDisable: tfaDisable,
      delOpen: delOpen, delCancel: delCancel, delGo: delGo, oauthLink: oauthLink,
    };
    host.addEventListener('click', function (ev) {
      var el = ev.target && ev.target.closest ? ev.target.closest('[data-as-act]') : null;
      if (!el || !host.contains(el)) return;
      var name = el.getAttribute('data-as-act');
      if (name === 'copySelf') return copySelf(el);
      if (!Object.prototype.hasOwnProperty.call(ACTIONS, name)) return;
      ACTIONS[name](el.getAttribute('data-as-arg'));
    });

    renderPassword();
    linkedSignins();
    var ready = tfaRefresh();
    return { actions: ACTIONS, ready: ready };
  }

  var api = { tfaAtRestNote: tfaAtRestNote, html: html, mount: mount, _escape: escape, _identity: identity };
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.AccountSecurity = api;
})(typeof self !== 'undefined' ? self : this);
