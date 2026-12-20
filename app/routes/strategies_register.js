'use strict';
/**
 * Read-only routes for the canonical RUNECLAW Top-10 Strategy Register:
 *   GET /strategies              — server-rendered HTML from app/data/register.json
 *   GET /api/strategies-register — read-only JSON payload + SHA-256 digest
 */
const { loadRegister, renderStrategiesPage } = require('../lib/strategies_register');

function pageHandler(req, res) {
  res.setHeader('Cache-Control', 'no-cache');
  res.type('html').send(renderStrategiesPage());
}

function apiHandler(req, res) {
  const { data, sha256 } = loadRegister();
  res.setHeader('Cache-Control', 'no-cache');
  res.setHeader('X-Register-SHA256', sha256);
  res.json({ sha256, register: data });
}

module.exports = { pageHandler, apiHandler };
