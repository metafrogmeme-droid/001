/**
 * The Sealed Gate Passport on a strategy agent's page (/agents/<slug>).
 *
 * Draws what GET /api/public/gate-passport/<slug> answers
 * (app/lib/gate_passport.js): two parts, read apart, each with its own state.
 *
 *   Sealed calls: the agent's newest calls, sealed when they opened, each
 *   with the day it was sealed on and that day's root. Today's calls have no
 *   root yet, and say so.
 *   Gate sheet: the strategy lab's published result for each gate in
 *   js/strategy-gates.js, with its date and lab commit.
 *
 * THREE ANSWERS, NEVER TWO, for each part. A sheet the lab has not published
 * reads "No gate sheet published yet"; a sheet that could not be read says
 * that, and shows none of its rows; a gate the sheet leaves out reads "Not
 * reported", never a fail or a pass. No calls is "No sealed calls yet"; calls
 * that could not be read say so. A passport the page could not fetch at all
 * says that, and nothing else.
 *
 * Colour is a claim: green only on a reported pass, red only on a reported
 * fail; info and not-reported stay muted.
 *
 * Served to the browser as `window.GatePassport`; required by the tests.
 */
(function (root) {
  'use strict';

  function esc(s) {
    return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function T(k, en) {
    try {
      var i = root.RCI18N;
      return (i && i.translate(k, i.getLang())) || en;
    } catch (e) { return en; }
  }
  function fill(tpl, map) {
    return String(tpl).replace(/\{(\w+)\}/g, function (whole, k) {
      return (map && map[k] != null) ? String(map[k]) : whole;
    });
  }
  function short(h) {
    h = String(h || '');
    return h.length > 18 ? h.slice(0, 10) + '…' + h.slice(-6) : h;
  }

  var STATUS = {
    pass: { key: 'gp.st_pass', en: 'Pass', color: 'var(--up)' },
    fail: { key: 'gp.st_fail', en: 'Fail', color: 'var(--down)' },
    info: { key: 'gp.st_info', en: 'Info', color: 'var(--text-2)' },
  };
  var MISSING = { key: 'gp.st_missing', en: 'Not reported', color: 'var(--text-3)' };

  function badge(s) {
    return '<span class="gp-badge" style="color:' + s.color + '">' + esc(T(s.key, s.en)) + '</span>';
  }

  function verdictLine(v) {
    if (!v || typeof v !== 'object') return '';
    var map = { total: v.blocking_total, n: v.blocking_reported,
      failed: (v.blocking_failed || []).length };
    if (v.state === 'rejected') {
      return '<p class="gp-verdict" style="color:var(--down)">'
        + esc(fill(T('gp.v_rejected', 'Rejected: {failed} of {total} blocking gates failed.'), map)) + '</p>';
    }
    if (v.state === 'passed') {
      return '<p class="gp-verdict">'
        + esc(fill(T('gp.v_passed', 'Passed every blocking gate ({total} of {total}).'), map)) + '</p>';
    }
    if (v.state === 'incomplete') {
      return '<p class="gp-verdict">'
        + esc(fill(T('gp.v_incomplete', 'Incomplete: {n} of {total} blocking gates reported, none failed.'), map)) + '</p>';
    }
    return '';
  }

  function gateRow(g) {
    var label = T('gate.' + g.id, g.label || g.id);
    var tag = g.blocking ? T('gp.tag_blocking', 'blocking') : T('gp.tag_info', 'info only');
    var s = g.reported ? STATUS[g.status] : MISSING;
    if (!s) s = MISSING;
    return '<tr data-gate="' + esc(g.id) + '">'
      + '<td><b>' + esc(label) + '</b> <span class="muted gp-tag">' + esc(tag) + '</span>'
      + (g.reported && g.note ? '<div class="muted gp-note">' + esc(g.note) + '</div>' : '') + '</td>'
      + '<td>' + badge(s) + '</td>'
      // The labels ride on the cells for a phone, where the head is hidden
      // and each row stacks. The commit shows git's short form; the full one
      // is its title, and the route and the MCP tool carry it whole.
      + '<td class="gp-mono gp-date" data-label="' + esc(T('gp.col_date', 'Date')) + '">'
      + (g.reported ? esc(g.date) : '—') + '</td>'
      + '<td class="gp-mono gp-commit" data-label="' + esc(T('gp.col_commit', 'Lab commit')) + '"'
      + (g.reported ? ' title="' + esc(g.lab_commit) + '">' + esc(String(g.lab_commit).slice(0, 7)) : '>—') + '</td>'
      + '</tr>';
  }

  function sheetHtml(gs) {
    var h = '<h3 class="gp-h">' + esc(T('gp.sheet_h', 'Gate sheet')) + '</h3>';
    if (gs && gs.state === 'absent') {
      return h + '<p class="gp-empty" data-gp="sheet-absent"><b>'
        + esc(T('gp.sheet_absent', 'No gate sheet published yet.')) + '</b> '
        + esc(T('gp.sheet_absent_note', 'The strategy lab has not published a gate sheet for this agent. Until it does, there is no result to show.'))
        + '</p>';
    }
    var sheet = gs && gs.state === 'published' && gs.sheet;
    if (!sheet || !Array.isArray(sheet.gates)) {
      return h + '<p class="gp-empty" data-gp="sheet-unreadable">'
        + esc(T('gp.sheet_unreadable', 'This agent’s gate sheet could not be read, so none of its results are shown.'))
        + '</p>';
    }
    return h + '<p class="muted gp-meta">' + esc(fill(T('gp.published', 'Published {date}'), { date: sheet.published_at })) + '</p>'
      + verdictLine(gs.verdict)
      + '<div class="gp-scroll"><table class="gp-table" data-gp="sheet">'
      + '<thead><tr><th>' + esc(T('gp.col_gate', 'Gate')) + '</th><th>' + esc(T('gp.col_result', 'Result'))
      + '</th><th>' + esc(T('gp.col_date', 'Date')) + '</th><th>' + esc(T('gp.col_commit', 'Lab commit')) + '</th></tr></thead>'
      + '<tbody>' + sheet.gates.map(gateRow).join('') + '</tbody></table></div>'
      + '<p class="prov">' + esc(T('gp.caveat', 'A gate result is a test on past data. It is not a promise of returns.')) + '</p>';
  }

  function dayText(d, c) {
    if (!d || d.state === 'unreadable') return T('gp.day_unreadable', 'Day root could not be read');
    if (d.state === 'open') return T('gp.day_open', 'Day still open: its root is fixed after midnight UTC');
    if (d.state !== 'rooted') return T('gp.day_unreadable', 'Day root could not be read');
    var line = fill(T('gp.day_root', 'Day root {root}'), { root: short(d.root) });
    if (c.in_root === true) line += ' · ' + T('gp.in_root', 'in the root');
    else if (c.in_root === false) line += ' · ' + T('gp.not_in_root', 'not in the root');
    if (d.anchors && d.anchors.length) {
      line += ' · ' + fill(T('gp.anchored', 'anchored on {chains}'),
        { chains: d.anchors.map(function (a) { return a.chain; }).join(', ') });
    }
    return line;
  }

  function callsHtml(s) {
    var h = '<h3 class="gp-h">' + esc(T('gp.calls_h', 'Sealed calls')) + '</h3>';
    if (!s || s.state !== 'read' || !Array.isArray(s.calls)) {
      return h + '<p class="gp-empty" data-gp="calls-unreadable">'
        + esc(T('gp.calls_unreadable', 'The sealed calls could not be read right now.')) + '</p>';
    }
    if (!s.calls.length) {
      return h + '<p class="gp-empty" data-gp="calls-none">'
        + esc(T('gp.calls_none', 'No sealed calls for this agent yet.')) + '</p>';
    }
    var days = {};
    (s.days || []).forEach(function (d) { days[d.day] = d; });
    return h + '<ul class="gp-calls" data-gp="calls">' + s.calls.map(function (c) {
      var src = c.source === 'own' ? T('gp.call_own', 'own trade') : T('gp.call_copied', 'copied pick');
      return '<li><span class="chip">' + esc(src) + '</span> '
        + '<code class="gp-mono" title="' + esc(c.seal) + '">' + esc(short(c.seal)) + '</code> '
        + '<span class="muted">' + esc(c.day) + ' · ' + esc(dayText(days[c.day], c)) + '</span> '
        + '<a href="/call/' + encodeURIComponent(c.key) + '">' + esc(T('gp.verify', 'Verify')) + ' ↗</a></li>';
    }).join('') + '</ul>'
      + '<p class="prov">' + esc(T('gp.calls_note', 'Each seal was written when the call opened, before its outcome existed. A finished UTC day’s root commits to every seal minted that day.')) + '</p>';
  }

  /** The whole passport, from the route's answer. */
  function html(data) {
    return '<section class="sc gp" id="gatePassportSection" aria-labelledby="gp-title">'
      + '<h2 class="gp-title" id="gp-title">' + esc(T('gp.h', 'Gate Passport')) + '</h2>'
      + '<p class="muted gp-intro">' + esc(T('gp.intro', 'Two records, read separately: the calls this agent sealed before their outcome, and the strategy lab’s gate sheet.'))
      + ' <a href="/#howWeTest">' + esc(T('test.h', 'How we test a strategy')) + '</a></p>'
      + callsHtml(data && data.seals)
      + sheetHtml(data && data.gate_sheet)
      + '</section>';
  }

  /** What the page shows when the passport could not be fetched at all. */
  function unreadableHtml() {
    return '<section class="sc gp" id="gatePassportSection" aria-labelledby="gp-title">'
      + '<h2 class="gp-title" id="gp-title">' + esc(T('gp.h', 'Gate Passport')) + '</h2>'
      + '<p class="gp-empty" data-gp="unreadable">' + esc(T('gp.unreadable', 'The Gate Passport could not be read right now.')) + '</p>'
      + '</section>';
  }

  /**
   * Fetch and draw one agent's passport into `host`, and draw it again when
   * the reader changes language.
   */
  function load(host, slug, fetchFn) {
    if (!host) return Promise.resolve(null);
    var state = { data: null, failed: false };
    function paint() { host.innerHTML = state.failed ? unreadableHtml() : (state.data ? html(state.data) : ''); }
    if (root.addEventListener) root.addEventListener('rc-lang', paint);
    return fetchFn('/api/public/gate-passport/' + encodeURIComponent(slug), { headers: { Accept: 'application/json' } })
      .then(function (r) {
        if (!r || !r.ok) throw new Error('HTTP ' + (r && r.status));
        return r.json();
      })
      .then(function (d) { state.data = d; paint(); return d; })
      .catch(function () { state.failed = true; paint(); return null; });
  }

  var api = { html: html, unreadableHtml: unreadableHtml, load: load, _short: short };
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.GatePassport = api;
})(typeof self !== 'undefined' ? self : this);
