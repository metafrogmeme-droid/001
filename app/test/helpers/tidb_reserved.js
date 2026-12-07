'use strict';
/**
 * What TiDB's parser refuses that a hand-written stand-in pool never did: a
 * reserved word used as a bare alias.
 *
 * Production, December 2026. The boot audit sent
 *
 *     SELECT id, totp_secret AS stored FROM users WHERE ...
 *
 * and TiDB answered ER_PARSE_ERROR (1064) on every boot, so TOTP_AT_REST
 * printed "could not be checked" where the count of plaintext 2FA seeds should
 * have been, and `scripts/reseal_totp_secrets.js`, the remedy that warning
 * names, would have died on the same SELECT. `STORED` is a reserved word (a
 * generated column ends `AS (expr) STORED`), and a reserved word is an
 * identifier only when it is quoted. The parser refuses the text before the
 * protocol matters: `query()` fails exactly as `execute()` does, so this is
 * not the prepared-DDL 1064 that `migrate()` routes around.
 * `routes/portfolio.js` carried the same alias (`COUNT(*) AS stored`), and on
 * TiDB its fallback read threw on that statement, so the route answered 502.
 *
 * Every suite stayed green, because every stand-in pool answered the statement
 * without parsing it: a test double more permissive than the database it
 * stands in for, the `LIMIT ?` lesson in db.js one class over.
 *
 * THE LIST IS TiDB's, NOT RECALLED. It is every keyword marked reserved in
 * `pkg/parser/keywords.go` (generated from `parser.y`) of
 * `github.com/pingcap/tidb/pkg/parser` v0.0.0-20261204192017-86e528b330bf,
 * Apache-2.0: 233 words. That parser rejected `SELECT a AS <word> FROM t` for
 * each of them, and accepted `status`, `value`, `total`, `count` and `user`.
 * Regenerate with
 *
 *     go mod init x && go get github.com/pingcap/tidb/pkg/parser@<version>
 *     grep -o '{"[A-Z_0-9]*", true, "reserved"}' \
 *       "$(go env GOMODCACHE)/github.com/pingcap/tidb/pkg/parser@<version>/keywords.go"
 *
 * A word a later TiDB reserves is missing until then, so this can miss a
 * refusal; it never invents one.
 *
 * ALIAS POSITIONS ONLY. `AS <word>` counts when the word is followed by a
 * comma, the end of the statement or of the string holding it, or a clause
 * that can follow a select-list or table alias. Both production statements
 * broke there. `CAST(x AS CHAR)`, `CREATE VIEW v AS SELECT` and TiDB's
 * `AS OF TIMESTAMP` put a reserved word after `AS` legally, and none of them
 * is followed by one of those. A subquery alias closed by `)` is not checked,
 * because a CAST type is closed the same way.
 */

const RESERVED = new Set(`
  ADD ALL ALTER ANALYZE AND ARRAY AS ASC BETWEEN BIGINT BINARY BLOB BOTH BY
  CALL CASCADE CASE CHANGE CHAR CHARACTER CHECK COLLATE COLUMN CONSTRAINT
  CONTINUE CONVERT CREATE CROSS CUME_DIST CURRENT_DATE CURRENT_ROLE
  CURRENT_TIME CURRENT_TIMESTAMP CURRENT_USER CURSOR DATABASE DATABASES
  DAY_HOUR DAY_MICROSECOND DAY_MINUTE DAY_SECOND DECIMAL DEFAULT DELAYED
  DELETE DENSE_RANK DESC DESCRIBE DISTINCT DISTINCTROW DIV DOUBLE DROP DUAL
  ELSE ELSEIF ENCLOSED ESCAPED EXCEPT EXISTS EXIT EXPLAIN FALSE FETCH
  FIRST_VALUE FLOAT FLOAT4 FLOAT8 FOR FORCE FOREIGN FROM FULLTEXT GENERATED
  GRANT GROUP GROUPS HAVING HIGH_PRIORITY HOUR_MICROSECOND HOUR_MINUTE
  HOUR_SECOND IF IGNORE ILIKE IN INDEX INFILE INNER INOUT INSERT INT INT1 INT2
  INT3 INT4 INT8 INTEGER INTERSECT INTERVAL INTO IS ITERATE JOIN KEY KEYS KILL
  LAG LAST_VALUE LATERAL LEAD LEADING LEAVE LEFT LIKE LIMIT LINEAR LINES LOAD
  LOCALTIME LOCALTIMESTAMP LOCK LONG LONGBLOB LONGTEXT LOW_PRIORITY MATCH
  MAXVALUE MEDIUMBLOB MEDIUMINT MEDIUMTEXT MIDDLEINT MINUTE_MICROSECOND
  MINUTE_SECOND MOD NATURAL NOT NO_WRITE_TO_BINLOG NTH_VALUE NTILE NULL
  NUMERIC OF ON OPTIMIZE OPTION OPTIONALLY OR ORDER OUT OUTER OUTFILE OVER
  PARTITION PERCENT_RANK PRECISION PRIMARY PROCEDURE RANGE RANK READ REAL
  RECURSIVE REFERENCES REGEXP RELEASE RENAME REPEAT REPLACE REQUIRE RESTRICT
  REVOKE RIGHT RLIKE ROW ROWS ROW_NUMBER SECOND_MICROSECOND SELECT SET SHOW
  SMALLINT SPATIAL SQL SQLEXCEPTION SQLSTATE SQLWARNING SQL_BIG_RESULT
  SQL_CALC_FOUND_ROWS SQL_SMALL_RESULT SSL STARTING STORED STRAIGHT_JOIN TABLE
  TABLESAMPLE TERMINATED THEN TIDB_CURRENT_TSO TINYBLOB TINYINT TINYTEXT TO
  TRAILING TRIGGER TRUE UNION UNIQUE UNLOCK UNSIGNED UNTIL UPDATE USAGE USE
  USING UTC_DATE UTC_TIME UTC_TIMESTAMP VALUES VARBINARY VARCHAR VARCHARACTER
  VARYING VIRTUAL WHEN WHERE WHILE WINDOW WITH WRITE XOR YEAR_MONTH ZEROFILL
`.trim().split(/\s+/));

/** `AS <word>` in an alias position; `\x60` is a backquote. */
const ALIAS = String.raw`\bAS\s+([A-Za-z_][A-Za-z0-9_$]*)(?=\s*(?:,|$|['"\x60]|\b(?:FROM|WHERE|JOIN|ON|USING|GROUP|ORDER|LIMIT|HAVING|UNION|INNER|LEFT|RIGHT|CROSS)\b))`;

/** Every alias position in `text`, and whether TiDB reserves the word there. */
function aliasesIn(text, flags) {
  return [...text.matchAll(new RegExp(ALIAS, flags))]
    .map((m) => ({ word: m[1], index: m.index, reserved: RESERVED.has(m[1].toUpperCase()) }));
}

/**
 * Every reserved word one SQL statement uses as a bare alias, in order.
 *
 * Case-insensitive, as SQL is: `as stored` fails exactly as `AS stored` does.
 * Quoted text is blanked first, because a word inside `'...'` is data and a
 * backquoted name is the quoting that makes a reserved word legal.
 */
function reservedAliases(sql) {
  const text = String(sql)
    .replace(/'(?:[^'\\]|\\.|'')*'/g, "''")
    .replace(/"(?:[^"\\]|\\.|"")*"/g, '""')
    .replace(/`[^`]*`/g, '``');
  return aliasesIn(text, 'gi').filter((a) => a.reserved).map((a) => a.word);
}

/**
 * The same reading over JavaScript source, for statements no test sends.
 *
 * Case-SENSITIVE on `AS` and on the clause words. Every statement in app/
 * writes its keywords in capitals, and English in a string does not: the
 * case-insensitive form flags "as of" and "as null, ..." in UI copy. A
 * statement written in lower case is therefore not checked here.
 *
 * @returns {Array<{word: string, index: number, reserved: boolean}>} every
 *   alias position, reserved or not, so a caller can tell "nothing reserved"
 *   from "nothing read"; `index` is an offset into `src`.
 */
function aliasesInSource(src) {
  return aliasesIn(String(src), 'g');
}

/**
 * Refuse a statement the way TiDB does, or return it.
 *
 * The error carries what mysql2 surfaces for a 1064 (`code`, `errno`,
 * `sqlState`), so a caller that reports only the code, as the boot audit
 * does, prints what production printed.
 */
function parseLikeTidb(sql) {
  const [word] = reservedAliases(sql);
  if (word === undefined) return sql;
  const err = new Error('You have an error in your SQL syntax; check the manual that '
    + `corresponds to your TiDB version for the right syntax to use near "${word} ..."`);
  err.code = 'ER_PARSE_ERROR';
  err.errno = 1064;
  err.sqlState = '42000';
  throw err;
}

module.exports = { RESERVED, reservedAliases, aliasesInSource, parseLikeTidb };
