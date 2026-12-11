'use strict';
/**
 * Cut a function declaration, or a brace-delimited body, out of browser
 * source so a test can run the REAL code in a vm.
 *
 * a_price_cell_carries_one_dollar_sign.test.js, the airdrop radar's test and
 * the leaderboard's each carry a private copy of these two functions. This is
 * the copy new tests share, so the next one does not make it four.
 *
 * Both refuse rather than return nothing: a name that is not there, or braces
 * that never balance, fail the test that asked, because an empty slice run in
 * a vm proves nothing about the code it was meant to be.
 */
const assert = require('node:assert/strict');

/** The text from `start` (an opening brace) to its matching close brace. */
function braced(src, start) {
  assert.equal(src[start], '{', 'braced() must start on an opening brace');
  let depth = 0;
  for (let j = start; j < src.length; j++) {
    if (src[j] === '{') depth++;
    else if (src[j] === '}') { depth--; if (depth === 0) return src.slice(start, j + 1); }
  }
  return assert.fail('unbalanced braces');
}

/** A function declaration's full text, refusing a name that is not there or is declared twice. */
function fnText(src, name) {
  const decl = `function ${name}(`;
  const i = src.indexOf(decl);
  assert.ok(i >= 0, `function ${name} not found`);
  assert.equal(src.indexOf(decl, i + 1), -1, `function ${name} is declared twice; a slice cannot know which one runs`);
  return src.slice(i, src.indexOf('{', i)) + braced(src, src.indexOf('{', i));
}

/** An inline `async () => { … }` loader's text, from a renderPanel call body. */
function inlineLoader(body) {
  const at = body.indexOf('async () =>');
  assert.ok(at >= 0, 'not an inline async loader');
  const open = body.indexOf('{', at);
  return body.slice(at, open) + braced(body, open);
}

module.exports = { braced, fnText, inlineLoader };
