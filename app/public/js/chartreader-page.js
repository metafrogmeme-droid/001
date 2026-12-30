'use strict';
/**
 * The ChartReader beta page (docs/chartreader-beta.md).
 *
 * It uploads one picture and prints what came back, as text. Every result
 * starts with the Experimental label: a reading prints the bot's own lines,
 * whose first line is that label, and anything else prints the label and one
 * sentence. A failed request is never drawn as an empty result.
 *
 * The page can do one thing with a result: show it. There is no button that
 * acts on one.
 */
(function (root, factory) {
  var api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (typeof document !== 'undefined') api.boot();
}(typeof window !== 'undefined' ? window : null, function () {
  // The bot's own string (bot/chartreader/reader.py LABEL); a test holds the two equal.
  var LABEL = '🧪 Experimental ChartReader beta, not trading advice';
  var MAX_BYTES = 5 * 1024 * 1024;
  var TYPES = { 'image/jpeg': true, 'image/png': true, 'image/webp': true };
  var TOO_LARGE = 'That picture is over the 5 MB limit.';
  var SENTENCES = {
    0: 'No answer from the server. Nothing was read. Try again later.',
    400: 'That file could not be sent as a picture.',
    401: 'Sign in first, then open this page again.',
    404: 'ChartReader beta is not open to this account.',
    413: TOO_LARGE,
    429: 'Too many requests. Wait a minute and try again.',
  };
  var BOT_SILENT = 'The bot did not answer. Nothing was read. Try again later.';
  var NOT_LINKED = 'This website is not connected to the trading bot. Nothing was read.';
  var UNREAD = 'The answer could not be read. Nothing was read.';

  /** null when the file may be uploaded, else the sentence that says why not. */
  function checkFile(file) {
    if (!file) return 'Choose a picture first.';
    if (!TYPES[file.type]) return 'That file is not a JPG, PNG or WebP picture.';
    if (!(file.size > 0)) return 'That file is empty.';
    if (file.size > MAX_BYTES) return TOO_LARGE;
    return null;
  }

  function sentence(text) {
    return { lines: [LABEL, text], muted: true };
  }

  /** What to print for a reply: { lines, muted }. lines[0] is always the label. */
  function view(status, body) {
    if (status === 503 && body && body.error === 'gateway_not_configured') return sentence(NOT_LINKED);
    if (status !== 200) return sentence(SENTENCES[status] || BOT_SILENT);
    var lines = body && typeof body === 'object' ? body.lines : null;
    var ok = Array.isArray(lines) && lines.length >= 2 && lines[0] === LABEL
      && lines.every(function (l) { return typeof l === 'string' && l.length > 0; });
    if (!ok) return sentence(UNREAD);
    return { lines: lines.slice(), muted: body.state !== 'read' };
  }

  function show(what) {
    var out = document.getElementById('cr-out');
    if (!out) return;
    out.replaceChildren();
    out.className = what.muted ? 'out muted' : 'out';
    what.lines.forEach(function (text) {
      var p = document.createElement('p');
      p.textContent = text;
      out.appendChild(p);
    });
  }

  /** The file's bytes as base64, without the "data:...;base64," prefix. */
  function base64Of(file) {
    return new Promise(function (resolve, reject) {
      var reader = new FileReader();
      reader.onload = function () {
        var url = String(reader.result || '');
        resolve(url.slice(url.indexOf(',') + 1));
      };
      reader.onerror = function () { reject(new Error('unreadable file')); };
      reader.readAsDataURL(file);
    });
  }

  /** {status, body}. A request that never got an answer is status 0, not an empty success. */
  function post(payload) {
    var opts = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) };
    try { opts.signal = AbortSignal.timeout(60000); } catch (e) { /* no timer here */ }
    return fetch('/api/chartreader/predict', opts).then(function (res) {
      return res.json().then(
        function (body) { return { status: res.status, body: body }; },
        function () { return { status: res.status, body: null }; }
      );
    }).catch(function () {
      return { status: 0, body: null };
    });
  }

  function value(id) {
    var node = document.getElementById(id);
    return node && typeof node.value === 'string' ? node.value.trim() : '';
  }

  function submit(event) {
    event.preventDefault();
    var input = document.getElementById('cr-file');
    var button = document.getElementById('cr-go');
    var file = input && input.files ? input.files[0] : null;
    var refused = checkFile(file);
    if (refused) { show(sentence(refused)); return; }
    if (button) button.disabled = true;
    show(sentence('Reading the chart. This can take up to a minute.'));
    base64Of(file).then(function (image) {
      return post({ image_b64: image, symbol: value('cr-symbol'), timeframe: value('cr-timeframe') });
    }, function () {
      return { status: 400, body: null };
    }).then(function (reply) {
      show(view(reply.status, reply.body));
      if (button) button.disabled = false;
    });
  }

  function boot() {
    var form = document.getElementById('cr-form');
    if (form) form.addEventListener('submit', submit);
  }

  return { LABEL: LABEL, checkFile: checkFile, view: view, boot: boot };
}));
