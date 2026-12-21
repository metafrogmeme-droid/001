'use strict';
/**
 * Read-only routes for the canonical RUNECLAW Top-10 Strategy Register:
 *   GET /strategies              — server-rendered HTML from app/data/register.json
 *   GET /api/strategies-register — sanitized public JSON payload + SHA-256 digest
 *
 * The JSON route is this module's router, mounted at /api/strategies-register
 * in server.js. It lives here and not on the app because server.js is a page
 * server and registers nothing under /api/ (scripts/guard_lint.py,
 * `server-js-serves-pages-not-data`): a data route there is checked by no
 * auth rule. The page is one HTML document, so server.js serves it with
 * `pageHandler`, as it serves every other page.
 *
 * Public by construction: `buildPublicRegisterPayload` is the one sanitized
 * reading of the register (no host, account or path details) and both routes
 * serve it. No account is in scope. `optionalAuth` reads a signed-in caller
 * and changes nothing about the answer.
 */
const express = require('express');
const { optionalAuth } = require('../auth');
const { buildPublicRegisterPayload, renderStrategiesPage } = require('../lib/strategies_register');

const router = express.Router();

function pageHandler(req, res) {
  res.setHeader('Cache-Control', 'no-cache');
  res.type('html').send(renderStrategiesPage());
}

function apiHandler(req, res) {
  const payload = buildPublicRegisterPayload();
  res.setHeader('Cache-Control', 'no-cache');
  res.setHeader('X-Register-SHA256', payload.sha256);
  res.json({ sha256: payload.sha256, register: payload });
}

router.get('/', optionalAuth, apiHandler);

router.pageHandler = pageHandler;
router.apiHandler = apiHandler;

module.exports = router;
