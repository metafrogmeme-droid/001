'use strict';
/**
 * The /pricing page, behind STARS_PAYMENTS_ENABLED in the website's own
 * environment.
 *
 * Off unless the variable is "1" or "true"; "yes" and "on" stay off. Read on
 * each request. The bot has a switch of the same name in its own
 * environment, and the two are separate: the bot's decides whether /upgrade
 * sells, this one decides whether the page is public. With this one on and
 * the bot's off, the page prints the bot's answer: payments are not open.
 *
 * Off, the public gets 404, the same answer as a path this server does not
 * have. An operator (plan admin, read from the database) still gets the page,
 * with the banner "Admin preview. Not public."
 *
 * The door is flag_on_for (lib/admin_preview.js). flag_on_for loads auth only
 * when the request carries a credential: requiring auth at load time exits
 * the process when JWT_SECRET is unset, and the public-route scan loads every
 * router without that variable.
 */

const fs = require('node:fs');
const path = require('node:path');

const { flag_on_for } = require('./admin_preview');

const FLAG = 'STARS_PAYMENTS_ENABLED';
const BANNER = 'Admin preview. Not public.';

// The files the flag hides while it is off, besides /pricing itself.
const GATED_PATHS = new Set(['/pricing.html', '/js/pricing-page.js', '/js/pricing-model.js']);

function flagOn(env) {
  const src = env || process.env;
  const v = String(src[FLAG] == null ? '' : src[FLAG]).trim().toLowerCase();
  return v === '1' || v === 'true';
}

function gate(flagIsOn, isOperator) {
  if (flagIsOn) return 'open';
  if (isOperator) return 'preview';
  return 'deny';
}

function pageFile() {
  return path.join(__dirname, '..', 'public', 'pricing.html');
}

function deliver(res, decision) {
  const banner = decision === 'preview'
    ? '<p class="pricing-banner" role="status">' + BANNER + '</p>'
    : '';
  const html = fs.readFileSync(pageFile(), 'utf8').replace('<!--PRICING_BANNER-->', banner);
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

/** Before express.static: the page and its scripts are 404 while the flag is off. */
function pageGate(req, res, next) {
  const p = req.path;
  if (!GATED_PATHS.has(p)) return next();
  decide(req, res, function (decision) {
    if (p !== '/pricing.html') return next();
    deliver(res, decision);
  });
}

module.exports = {
  FLAG, BANNER, GATED_PATHS, flagOn, gate, decisionFor, pageGate, pageFile, sendPage, deliver,
};
