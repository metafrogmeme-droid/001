'use strict';
/**
 * v2.1 receipts on the website, behind V21_RECEIPTS_ENABLED in the website's
 * own environment.
 *
 * Off unless the variable is "1" or "true"; "yes" and "on" stay off. Read on
 * each request. The bot has a switch of the same name in its own
 * environment, and the two are separate: the bot's decides whether it asks
 * for a seal before it sends a flip, this one whether the website mints one
 * (the bot's sync routes answer 404 while it is off) and whether
 * /v21-receipts and GET /api/v21/receipts are public.
 *
 * Off, the public gets 404 for the page, its script and the list, the same
 * answer as a path this server does not have. An operator (plan admin, read
 * from the database) still gets them, with the banner "Admin preview. Not
 * public." A receipt already minted stays verifiable by its key
 * (GET /api/call/v21:<seal>) whatever this says: its seal is in a day's
 * root, and a leaf nobody can look up again is a leaf nobody can check.
 *
 * The door is flag_on_for (lib/admin_preview.js), which loads auth only when
 * the request carries a credential.
 */

const fs = require('node:fs');
const path = require('node:path');

const { flag_on_for } = require('./admin_preview');

const FLAG = 'V21_RECEIPTS_ENABLED';
const BANNER = 'Admin preview. Not public.';

// The files the flag hides while it is off, besides /v21-receipts itself. The
// model is not one of them: /call/<key> draws a receipt's delivery with it,
// and it renders only what it is handed.
const GATED_PATHS = new Set(['/v21-receipts.html', '/js/v21-receipts-page.js']);

function flagOn(env) {
  const src = env || process.env;
  const v = String(src[FLAG] == null ? '' : src[FLAG]).trim().toLowerCase();
  return v === '1' || v === 'true';
}

function pageFile() {
  return path.join(__dirname, '..', 'public', 'v21-receipts.html');
}

function deliver(res, decision) {
  const banner = decision === 'preview'
    ? '<p class="receipts-banner" role="status">' + BANNER + '</p>'
    : '';
  const html = fs.readFileSync(pageFile(), 'utf8').replace('<!--V21_RECEIPTS_BANNER-->', banner);
  res.setHeader('Cache-Control', 'no-cache');
  res.type('html').send(html);
}

/** 'open' (public), 'preview' (the operator, flag off) or 'deny'. A failed read is deny. */
function decisionFor(req) {
  return flag_on_for(req, FLAG).then(function (on) {
    if (on !== true) return 'deny';
    if (flagOn() === true) return 'open';
    return 'preview';
  }).catch(function () {
    return 'deny';
  });
}

function notFound(res) {
  return res.status(404).type('text/plain').send('Not found');
}

function decide(req, res, onOpen) {
  decisionFor(req).then(function (decision) {
    if (decision === 'deny') return notFound(res);
    return onOpen(decision);
  }).catch(function () {
    if (!res.headersSent) notFound(res);
  });
}

function sendPage(req, res) {
  decide(req, res, function (decision) { deliver(res, decision); });
}

/** Before express.static: the page and its script are 404 while the flag is off. */
function pageGate(req, res, next) {
  const p = req.path;
  if (!GATED_PATHS.has(p)) return next();
  decide(req, res, function (decision) {
    if (p !== '/v21-receipts.html') return next();
    deliver(res, decision);
  });
}

module.exports = { FLAG, BANNER, GATED_PATHS, flagOn, decisionFor, pageGate, pageFile, sendPage, deliver };
