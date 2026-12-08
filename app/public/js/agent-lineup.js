/**
 * The Agents tab's lineup: the live v2.1 card, and the order of the cards.
 *
 * THE LIVE CARD. v2.1 is the strategy the bot trades live, on Bitget. Of it
 * the website holds the signal board (GET /api/signals/v21, the answer the
 * Signals tab's v2.1 panel draws) and nothing else: no fill, no closed trade
 * and no return on this website is tied to v2.1. So the card is made from
 * that answer alone (the recipe's first line, its markets, and which 15m
 * close the board last read) and its six readings say "not measured". Not a
 * dash, which reads as a zero, and not a figure from another book. It is not
 * offered for follow: the follow door refuses any id outside the catalogue,
 * and this id is not even a slug the door accepts, so no follow can be
 * stored against it and no card can show one.
 *
 * THE ORDER. v2.1 first, then the agents offered for follow, then the rest.
 * Inside each group: a measured profit factor, highest first; then a record
 * with no profit factor (a flat book, or a ratio the card prints as a dash);
 * then no track record. Ties go by name, case folded and then as written,
 * and then by id, so the order is the same on every load and in every
 * browser, whatever order the catalogue arrived in.
 *
 * The profit factor read here is the one the card prints
 * (AgentScorecard.profitFactor, which `readings` uses), and "has a track
 * record" is the test the card's score block makes before it paints six
 * tiles (dashboard.js scoreBlock). An order that read either another way
 * would place a card by a number it does not show.
 *
 * Dual export: browser (window.AgentLineup) + Node (require).
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.AgentLineup = api;
}(typeof self !== 'undefined' ? self : this, function (root) {
  'use strict';

  // Not a slug. The follow door takes /^[a-z0-9][a-z0-9-]{0,63}$/ only
  // (routes/copy.js), so no catalogue agent, no community strategy and no
  // stored follow can carry this id.
  const V21_ID = 'v2.1-live';
  const NAME = 'v2.1';
  const VENUE = 'Bitget';
  // The Signals tab's v2.1 panel (`#view/section` scrolls to `p-v21`), and
  // the leaderboard view.
  const BOARD_HREF = '#signals/v21';
  const LEADERBOARD_HREF = '#leaderboard';
  const NOT_MEASURED = 'not measured';
  const TILES = ['Return', 'Profit factor', 'Win rate', 'Max DD', 'Sharpe', 'Trades'];

  const TAGLINE = 'The strategy the bot trades live. Its signals are public on the v2.1 board.';
  const NO_RECORD = 'No trade record on this website is tied to v2.1, so its return, profit '
    + 'factor, win rate, drawdown and trades are not measured here.';
  const HOW_UNREAD = {
    absent: 'Its recipe comes with the board\'s reading, and none has reached the website yet.',
    unreadable: 'Its recipe comes with the board\'s reading, and the board could not be read just now.',
  };
  const BOARD_UNREADABLE = 'v2.1 board: could not be read just now. Nothing is shown in its place.';

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"]/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;',
    }[c]));
  }

  /** A sibling model: the loaded script in a browser, the file under Node. */
  function model(name, file) {
    if (root && root[name]) return root[name];
    if (typeof require === 'function') {
      try { return require(file); } catch (e) { return null; }
    }
    return null;
  }
  const boardModel = () => model('V21BoardModel', './v21-board-model.js');
  const scorecardModel = () => model('AgentScorecard', './agent-scorecard.js');

  // ── the live card ────────────────────────────────────────────────────────

  /**
   * The live card, from the board door's answer: the body of GET
   * /api/signals/v21, or null when the read failed. The board model checks
   * the answer (one reading of it); anything it refuses is a failed read.
   * `board.state` is one of four: read and stale (a reading, current or not
   * when it was served), absent (none has reached the website), unreadable.
   */
  function liveV21Agent(payload) {
    const Board = boardModel();
    let reading = null;
    if (Board && payload != null) {
      try { reading = Board.readingOf(payload); } catch (e) { reading = null; }
    }
    const state = reading ? reading.state : 'unreadable';
    const facts = reading ? reading.facts : null;
    return {
      id: V21_ID,
      live: true,
      name: NAME,
      icon: '📡',
      venue: VENUE,
      tagline: TAGLINE,
      how: facts ? facts.lines[0] : HOW_UNREAD[state],
      markets: facts ? facts.crypto.length + facts.nonCrypto.length : null,
      board: { state: state, as_of_ms: reading && reading.board ? reading.board.as_of_ms : null },
      // The follow rule's own word: false is "not offered". Nothing on this
      // card could make it an offer; the door refuses the id outright.
      copy_follow: false,
      // Not a preset the bot can be armed with: no "Run on my bot".
      live_runs: false,
      scorecard: null,
    };
  }

  /** The live card, and only it: a catalogue agent that says `live` is not v2.1. */
  function isLive(agent) {
    return !!agent && agent.live === true && agent.id === V21_ID;
  }

  /** The sentence under the live card's readings: which close the board last read. */
  function boardLine(agent) {
    const b = (agent && agent.board) || {};
    const Board = boardModel();
    if (b.state === 'absent') return Board ? Board.ABSENT_TEXT : BOARD_UNREADABLE;
    if ((b.state === 'read' || b.state === 'stale') && Board && Number.isSafeInteger(b.as_of_ms)) {
      const when = Board.dayClockText(b.as_of_ms);
      return b.state === 'read'
        ? 'v2.1 board: the reading of the 15m close on ' + when + '.'
        : 'v2.1 board: not current. Its last reading is of the 15m close on ' + when + '.';
    }
    return BOARD_UNREADABLE;
  }

  /** The live card's chips: the label, the venue, and the markets its recipe reads. */
  function liveChipsHtml(agent) {
    const chip = (attr, text) => '<span class="chip"' + attr + ' style="font-size:11px">' + esc(text) + '</span>';
    return chip(' data-live="v2.1"', '● Live')
      + chip('', VENUE)
      + (Number.isSafeInteger(agent && agent.markets) ? chip('', agent.markets + ' markets') : '');
  }

  /**
   * The live card's six readings, in the score block's grid: each one "not
   * measured", the reason under them, and the board's last reading.
   */
  function liveRecordHtml(agent) {
    const state = agent && agent.board ? agent.board.state : 'unreadable';
    const gridStyle = 'display:grid;grid-template-columns:repeat(3,minmax(0,1fr));'
      + 'gap:10px 12px;align-items:start';
    const tiles = TILES.map((k) => '<div class="agent-metric" data-metric="' + esc(k) + '" style="min-width:0">'
      + '<span class="muted agent-metric-k" style="display:block;font-size:10px;'
      + 'text-transform:uppercase;letter-spacing:.03em">' + esc(k) + '</span>'
      + '<span class="muted" data-metric-value data-measured="no" style="display:block;'
      + 'font-size:var(--fs-sm)">' + esc(NOT_MEASURED) + '</span></div>').join('');
    return '<div class="agent-metrics" style="' + gridStyle + '">' + tiles + '</div>'
      + '<p class="muted small" data-record="not-measured" style="margin:4px 0 0">' + esc(NO_RECORD) + '</p>'
      + '<p class="muted" data-v21-board="' + esc(state) + '" style="font-size:10px;margin:4px 0 0">'
      + esc(boardLine(agent)) + '</p>';
  }

  /** Where the live card points: the v2.1 board and the leaderboard. */
  function liveLinksHtml() {
    return '<a class="btn btn--ghost btn--sm" href="' + BOARD_HREF + '" data-live-link="board">v2.1 board</a>'
      + '<a class="btn btn--ghost btn--sm" href="' + LEADERBOARD_HREF + '" data-live-link="leaderboard">Leaderboard</a>';
  }

  // ── the order ────────────────────────────────────────────────────────────

  /**
   * Whether the card prints six readings from a record: the score block's
   * own test. A reason from the catalogue for leaving the record out, or no
   * metrics, is no track record.
   */
  function hasRecord(agent) {
    const sc = agent && agent.scorecard;
    if (!sc) return false;
    if (typeof sc.omitted === 'string' && sc.omitted) return false;
    return !!sc.metrics;
  }

  const text = (v) => (v == null ? '' : String(v));
  const cmp = (a, b) => (a < b ? -1 : (a > b ? 1 : 0));

  /**
   * The lineup in its order, as a new list. The list handed in is not
   * reordered. Throws when the card's reading did not load: an order made
   * without it would sort by a number no card shows.
   */
  function orderLineup(agents) {
    const Score = scorecardModel();
    if (!Score) throw new Error('agent-scorecard.js did not load');
    const keyed = (Array.isArray(agents) ? agents : []).map((a) => {
      const recorded = hasRecord(a);
      const pf = recorded ? Score.profitFactor(a.scorecard.metrics) : null;
      return {
        a: a,
        group: isLive(a) ? 0 : (Score.followOffer(a) === 'offered' ? 1 : 2),
        // 0 a measured profit factor, 1 a record without one, 2 no record.
        rank: !recorded ? 2 : (pf === null ? 1 : 0),
        pf: pf,
        folded: text(a && a.name).toLowerCase(),
        name: text(a && a.name),
        id: text(a && a.id),
      };
    });
    keyed.sort((x, y) => (x.group - y.group)
      || (x.rank - y.rank)
      || (x.rank === 0 ? cmp(y.pf, x.pf) : 0)
      || cmp(x.folded, y.folded)
      || cmp(x.name, y.name)
      || cmp(x.id, y.id));
    return keyed.map((k) => k.a);
  }

  return {
    V21_ID, BOARD_HREF, LEADERBOARD_HREF, NOT_MEASURED,
    liveV21Agent, isLive, liveChipsHtml, liveRecordHtml, liveLinksHtml,
    hasRecord, orderLineup,
  };
}));
