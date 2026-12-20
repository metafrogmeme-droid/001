'use strict';
/**
 * Read-only routes for the canonical RUNECLAW Top-10 Strategy Register:
 *   GET /strategies              — server-rendered HTML from app/data/register.json
 *   GET /api/strategies-register — sanitized public JSON payload + SHA-256 digest
 */
const { buildPublicRegisterPayload, renderStrategiesPage } = require('../lib/strategies_register');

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

module.exports = { pageHandler, apiHandler };
