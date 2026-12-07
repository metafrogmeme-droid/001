'use strict';
/**
 * No statement this server sends uses a TiDB reserved word as a bare alias.
 *
 * Production, December 2026: `SELECT id, totp_secret AS stored FROM users ...`
 * was answered ER_PARSE_ERROR (1064) on every boot, so the TOTP_AT_REST audit
 * could not take the count it exists to take, and `routes/portfolio.js` sent
 * `SELECT COUNT(*) AS stored FROM trades ...` on its fallback path, which on
 * TiDB threw and turned the fallback into a 502. Both were green here, because
 * the stand-in pools answering for the database never parsed what they were
 * sent. `helpers/tidb_reserved.js` has the story and the list. This file
 * checks that reading against TiDB's own parser and sweeps what ships.
 */

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { codeOnly } = require('./helpers/code_only');
const tidb = require('./helpers/tidb_reserved');

const APP = path.join(__dirname, '..');

// TiDB's answers, not expectations. Each statement went through
// github.com/pingcap/tidb/pkg/parser at the version the helper names, and the
// list is what that parser refused. Both arms, because a reading that only
// ever says "refuse" would pass a refusal-only table.
const AGAINST_TIDB = [
  // Refused. The two production statements first.
  ["SELECT id, totp_secret AS stored FROM users WHERE totp_secret IS NOT NULL AND totp_secret <> ''", ['stored']],
  ['SELECT COUNT(*) AS stored FROM trades WHERE user_id = ?', ['stored']],
  ['select id, totp_secret as stored from users', ['stored']],
  ['SELECT a AS stored, b FROM t', ['stored']],
  ['SELECT user_id, COUNT(*) AS rank FROM trades GROUP BY user_id', ['rank']],
  ['SELECT a AS virtual FROM t', ['virtual']],
  ['SELECT a FROM t AS key WHERE 1', ['key']],
  // Accepted.
  ["SELECT id, totp_secret AS stored_value FROM users WHERE totp_secret IS NOT NULL AND totp_secret <> ''", []],
  ['SELECT COUNT(*) AS stored_rows FROM trades WHERE user_id = ?', []],
  ['SELECT id, totp_secret AS `stored` FROM users', []],
  ['SELECT a AS status FROM t', []],
  ["SELECT 'x AS stored, y' AS label FROM t", []],
  ['SELECT CAST(x AS CHAR) AS c FROM t', []],
  ['SELECT CAST(x AS DECIMAL(20,8)) AS d FROM t', []],
  ['SELECT CAST(x AS UNSIGNED) FROM t', []],
  ['CREATE VIEW v AS SELECT 1', []],
  ["SELECT * FROM t AS OF TIMESTAMP '2026-12-01 00:00:00'", []],
  ['WITH c AS (SELECT 1 AS n) SELECT n FROM c', []],
];

test('the reading agrees with TiDB\'s parser, refused and accepted alike', () => {
  for (const [sql, refused] of AGAINST_TIDB) {
    assert.deepEqual(tidb.reservedAliases(sql), refused, sql);
    if (refused.length) {
      assert.throws(() => tidb.parseLikeTidb(sql),
        (e) => e.code === 'ER_PARSE_ERROR' && e.errno === 1064, sql);
    } else {
      assert.equal(tidb.parseLikeTidb(sql), sql);
    }
  }
  // The list the helper's comment describes, holding the word production hit
  // and not the unreserved keyword beside it.
  assert.equal(tidb.RESERVED.size, 233);
  assert.ok(tidb.RESERVED.has('STORED'));
  assert.ok(!tidb.RESERVED.has('STATUS'));
});

/** Every .js file the server or an operator runs: app/*.js, lib/, routes/, scripts/. */
function shipped() {
  const out = fs.readdirSync(APP).filter((f) => f.endsWith('.js')).map((f) => path.join(APP, f));
  const walk = (dir) => {
    for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
      const p = path.join(dir, e.name);
      if (e.isDirectory()) walk(p);
      else if (e.name.endsWith('.js')) out.push(p);
    }
  };
  for (const d of ['lib', 'routes', 'scripts']) walk(path.join(APP, d));
  return out;
}

test('no statement the server or its scripts send aliases to a TiDB reserved word', () => {
  // A SCAN, because most of these statements reach no stand-in that parses
  // them, and none of them reaches a TiDB in CI. Comments are blanked first:
  // one quoting the statement it warns about is not a statement.
  let read = 0;
  const offenders = [];
  for (const f of shipped()) {
    const src = codeOnly(fs.readFileSync(f, 'utf8'));
    for (const a of tidb.aliasesInSource(src)) {
      read += 1;
      if (!a.reserved) continue;
      const line = src.slice(0, a.index).split('\n').length;
      offenders.push(`${path.relative(APP, f)}:${line}: AS ${a.word}`);
    }
  }
  assert.ok(read >= 40,
    `only ${read} aliases read: the reading has drifted and this sweep checks nothing`);
  assert.deepEqual(offenders, [],
    'TiDB answers each of these with ER_PARSE_ERROR (1064), on query() and execute() '
    + 'alike. Rename the alias, or quote it in backquotes.');
});
