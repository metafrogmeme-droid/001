/**
 * The gates the strategy lab puts every strategy through: one list, read by
 * every surface that names them.
 *
 * The homepage's "How we test a strategy" section prints them, and a gate
 * sheet (one per strategy agent, published by the lab) reports a result for
 * each. Two hand-written copies of the list would be two answers, and the
 * first one to drift would be the homepage claiming a check the sheets do not
 * report. So both read this file: the page's static list is checked against
 * it by app/test/the_home_page_says_how_a_strategy_is_tested.test.js.
 *
 * `blocking: true` means a strategy that fails the check is rejected.
 * `blocking: false` means the result is published for information and does
 * not decide anything.
 *
 * The English here is also the dictionary's English (gate.<id> and
 * gate.<id>_what in i18n.js); the test above fails when they differ.
 *
 * NO RESULTS LIVE HERE. This is the method, not a measurement: what a check
 * found for a given strategy is that strategy's gate sheet, and a strategy
 * with no sheet has no result to show.
 *
 * Served to the browser as `window.StrategyGates`, and required by the server.
 */
(function (root) {
  'use strict';

  var GATES = Object.freeze([
    Object.freeze({ id: 'g1_in_sample', label: 'G1 in-sample', blocking: true,
      what: 'Net of costs, the strategy has to show an edge on the data it was built on.' }),
    Object.freeze({ id: 'g2_permutation', label: 'G2 permutation test', blocking: true,
      what: 'The same rules run on shuffled price history. The real result has to beat what chance produces.' }),
    Object.freeze({ id: 'g3_walk_forward', label: 'G3 walk-forward', blocking: true,
      what: 'Fitted on a rolling window and scored only on the stretch that follows, which it has not seen.' }),
    Object.freeze({ id: 'g4_walk_forward_permutation', label: 'G4 walk-forward permutation', blocking: true,
      what: 'The walk-forward result has to beat the same procedure run on shuffled history.' }),
    Object.freeze({ id: 'parameter_plateau', label: 'Parameter plateau', blocking: true,
      what: 'Nearby settings have to score close to the chosen ones. A lone peak is treated as luck.' }),
    Object.freeze({ id: 'cost_2x', label: '2x-cost net check', blocking: true,
      what: 'Fees and slippage doubled. The result has to stay positive after costs.' }),
    Object.freeze({ id: 'delay_1bar', label: '+1-bar delay check', blocking: true,
      what: 'Every entry and exit filled one bar late. The edge has to survive it.' }),
    Object.freeze({ id: 'best_trade_removed', label: 'Best-trade-removed check', blocking: true,
      what: 'The single best trade is taken out. The result must not depend on it.' }),
    Object.freeze({ id: 'random_entry_baseline', label: 'Random-entry baseline', blocking: false,
      what: 'The same exits on random entries, shown for comparison.' }),
    Object.freeze({ id: 'regime_split', label: 'Regime split', blocking: false,
      what: 'Results shown separately for trending, ranging and volatile periods.' }),
    Object.freeze({ id: 'survivorship', label: 'Survivorship', blocking: false,
      what: 'Whether the coin list includes coins that were later delisted, and what leaving them out would flatter.' }),
  ]);

  function byId(id) {
    for (var i = 0; i < GATES.length; i++) if (GATES[i].id === id) return GATES[i];
    return null;
  }

  var api = { GATES: GATES, byId: byId };
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.StrategyGates = api;
})(typeof self !== 'undefined' ? self : this);
