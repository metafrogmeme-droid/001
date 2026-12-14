'use strict';
/**
 * No page and no script on the site writes an inline event handler.
 *
 * `script-src` is hash-based with no 'unsafe-inline' (lib/csp.js, M14), and an
 * inline `onclick=` / `onerror=` has no hash form. The browser does not run
 * it: it logs "Executing inline event handler violates ... script-src" and
 * the control quietly does nothing.
 *
 * `csp_no_unsafe_inline.test.js` already refuses one in a served PAGE. It
 * reads `*.html` only, and three survived in the markup `js/dashboard.js`
 * writes at runtime (found on the live site, 13 Dec 2026):
 *
 *   the Signals row's "verify" link   onclick="event.stopPropagation()"
 *   a Worlds NFT image                onerror="…classList.add('nft-noimg')"
 *   the Worlds identity avatar        onerror="this.replaceWith(…)"
 *
 * The first was also unneeded: the dashboard's delegated click handler
 * already ignores a click inside `a, button`, so the link never opened the
 * chart. The images now carry `data-img-fallback` and a capture-phase
 * listener does the fallback; the_dashboard_needs_no_inline_handler.smoke
 * drives both in Chromium under the site's own script-src.
 *
 * Comments are blanked first (helpers/code_only.js for script, `<!-- -->` for
 * markup): index.html's dispatcher comment quotes `onclick="fn()"` while
 * explaining why there are none.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const { codeOnly } = require('./helpers/code_only');
const { braced } = require('./helpers/fn_slice');

const PUBLIC = path.join(__dirname, '..', 'public');

/** HTML with its comments removed and each inline script's comments blanked. */
function htmlCodeOnly(html) {
  return html
    .replace(/<!--[\s\S]*?-->/g, (c) => c.replace(/[^\n]/g, ' '))
    .replace(/(<script\b[^>]*>)([\s\S]*?)(<\/script>)/gi, (_, open, body, close) => open + codeOnly(body) + close);
}

/**
 * Inline handlers in code-only text: an on* attribute inside a tag, or a
 * quoted on* attribute anywhere (markup assembled across string pieces).
 * A property assignment (`el.onclick = fn`) is not markup and is not matched.
 */
function inlineHandlers(code) {
  const hits = new Map();
  const add = (index) => {
    const line = code.slice(0, index).split('\n').length;
    hits.set(line, code.split('\n')[line - 1].trim().slice(0, 140));
  };
  for (const m of code.matchAll(/<[a-zA-Z][\w-]*\b[^<>]*?\son[a-z]+\s*=/g)) add(m.index + m[0].length);
  for (const m of code.matchAll(/(?<![\w.$])on[a-z]{3,}\s*=\s*\\?["'`]/g)) add(m.index);
  return [...hits].map(([line, text]) => `${line}: ${text}`);
}

function files() {
  const out = [];
  for (const f of fs.readdirSync(path.join(PUBLIC, 'js'))) {
    if (f.endsWith('.js')) out.push({ file: path.join(PUBLIC, 'js', f), code: (s) => codeOnly(s) });
  }
  const walk = (dir) => {
    for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, e.name);
      if (e.isDirectory()) walk(full);
      else if (e.name.endsWith('.html')) out.push({ file: full, code: htmlCodeOnly });
    }
  };
  walk(PUBLIC);
  return out;
}

test('the detector finds an inline handler and passes what is not one (both arms)', () => {
  const found = (s) => inlineHandlers(codeOnly(s)).length;
  assert.equal(found('const a = `<img src="${u}" alt="" onerror="this.remove()">`;'), 1);
  assert.equal(found(`const a = \`<a href="/call/x" title="t" onclick="event.stopPropagation()">v</a>\`;`), 1);
  assert.equal(found(`const a = '<button class="b"' + ' onclick=\\"go()\\">x</button>';`), 1);
  assert.equal(found('<div><img src=x onerror=alert(1)></div>'), 1, 'an unquoted attribute in a tag');
  assert.equal(found('b.onclick = doWalletLogin; img.onerror = null;'), 0, 'a property is not markup');
  assert.equal(found("img.addEventListener('error', fb, { once: true });"), 0);
  assert.equal(found('/* every former onclick="fn()" is now data-act */ const x = 1;'), 0,
    'a comment quoting the shape is not the shape');
  assert.equal(inlineHandlers(htmlCodeOnly('<!-- <a onclick="x()"> --><p>hi</p>')).length, 0);
  assert.equal(inlineHandlers(htmlCodeOnly('<a href="#" onclick="x()">x</a>')).length, 1);
});

test('no public script or page writes an inline event handler', () => {
  const all = files();
  assert.ok(all.filter((f) => f.file.endsWith('.js')).length > 100,
    `only ${all.length} files scanned: the walk drifted`);
  assert.ok(all.some((f) => f.file.endsWith(path.join('js', 'dashboard.js'))));
  const offenders = [];
  for (const f of all) {
    for (const hit of inlineHandlers(f.code(fs.readFileSync(f.file, 'utf8')))) {
      offenders.push(`${path.relative(PUBLIC, f.file)}:${hit}`);
    }
  }
  assert.deepEqual(offenders, [],
    'script-src has no hash form for an inline handler, so the browser refuses it; '
    + 'use a data- attribute and addEventListener instead');
});

test('the dashboard click handler leaves a link inside a symbol row to the link', () => {
  // The verify link sits inside the Signals row's [data-sym] cell. It needs no
  // stopPropagation because the one delegated handler that opens the symbol
  // chart refuses a click that landed inside `a, button`.
  const src = codeOnly(fs.readFileSync(path.join(PUBLIC, 'js', 'dashboard.js'), 'utf8'));
  const decl = "document.body.addEventListener('click', (e) => ";
  const at = src.indexOf(decl);
  assert.ok(at >= 0, 'the delegated click handler moved; re-read this test');
  assert.equal(src.indexOf(decl, at + 1), -1, 'two delegated body click handlers; a slice cannot know which');
  const body = braced(src, at + decl.length);
  const branch = body.slice(body.indexOf("closest('[data-sym]')"));
  assert.ok(branch.length < body.length, 'the [data-sym] branch is gone');
  const open = branch.indexOf('openSymbol(');
  assert.ok(open > 0, 'the [data-sym] branch no longer opens the symbol');
  assert.match(branch.slice(0, open), /!e\.target\.closest\('a, button'\)/,
    'a click on a link inside a symbol row would open the chart as well as follow the link');
});
