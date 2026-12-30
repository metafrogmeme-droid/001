'use strict';
/**
 * ChartReader beta on the website, behind CHARTREADER_BETA
 * (docs/chartreader-beta.md).
 *
 * Off unless the variable is "1" or "true". "yes" and "on" stay off. Read on
 * each request. This is the website's own switch. The bot has a switch of the
 * same name in its own environment, and the two are separate: with this one
 * off the page, its script and its route are 404 for everyone; with this one
 * on and the bot's off, the bot answers 404 and so does the route.
 *
 * There is no admin preview. The beta is hidden by its address and by the
 * bot's allowlist (CHARTREADER_BETA_USERS), not by who is signed in here, so
 * this flag is not registered with lib/admin_preview.
 *
 * The page is unlisted: no menu links it, the sitemap does not list it,
 * robots.txt disallows it (lib/sitemap.js DISALLOW) and it says noindex.
 */

const path = require('node:path');

const FLAG = 'CHARTREADER_BETA';

function flagOn(env) {
  const src = env || process.env;
  const v = String(src[FLAG] == null ? '' : src[FLAG]).trim().toLowerCase();
  return v === '1' || v === 'true';
}

function pageFile() {
  return path.join(__dirname, '..', 'public', 'chartreader.html');
}

function notFound(res) {
  return res.status(404).type('text/plain').send('Not found');
}

/** The /chartreader document. 404 for everyone while the switch is off. */
function sendPage(req, res) {
  if (flagOn() !== true) return notFound(res);
  res.setHeader('Cache-Control', 'no-store');
  return res.sendFile(pageFile(), (err) => {
    if (err && !res.headersSent) notFound(res);
  });
}

/**
 * Ahead of express.static, so public/chartreader.html and its script are not
 * files anyone can open while the switch is off.
 */
function pageGate(req, res, next) {
  const p = req.path;
  if (p !== '/chartreader.html' && p !== '/js/chartreader-page.js') return next();
  if (flagOn() !== true) return notFound(res);
  if (p === '/chartreader.html') return sendPage(req, res);
  return next();
}

module.exports = { FLAG, flagOn, pageFile, pageGate, sendPage };
