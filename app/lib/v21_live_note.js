'use strict';
/**
 * What the v2.1 board may say about the live execution bot.
 *
 * The board draws the recipe this repository's bot computes the v2.1 signal
 * with (bot/core/v21/recipe.py, pushed with every reading). The bot that
 * executes v2.1 live is a separate program, and it may differ from that
 * recipe in two ways: it may still enter a flip after the board's entry
 * window has closed, and on its real-size tier it may cap its stop at a
 * percent of the entry. Neither number is this repository's to know, so the
 * operator states them here, and the board's recipe block then says that live
 * may differ, and by how much (public/js/v21-board-model.js). Unset, the board
 * says what it always said, and both doors answer what they always answered.
 *
 *   V21_LIVE_LATE_ENTRY_MINUTES  whole minutes from the first 15m close of the
 *                                new side, 1 to 1440
 *   V21_LIVE_STOP_CAP_PCT        percent of the entry price, above 0 and at
 *                                most 50, with at most two decimals
 *
 * Both are WEB settings: they go in ~/runeclaw-persist/web.env, never the
 * bot's .env. They are read when a door is asked, so a change needs no
 * rebuild. A value that is set and cannot be read is left out and named once
 * in the log (its name, not its text): it is never drawn as a number, and it
 * never stops the board.
 */

const ENV_LATE_ENTRY = 'V21_LIVE_LATE_ENTRY_MINUTES';
const ENV_STOP_CAP = 'V21_LIVE_STOP_CAP_PCT';
const MAX_MINUTES = 1440;
const MAX_PERCENT = 50;

const warned = new Set();

function leftOut(name) {
  if (warned.has(name)) return;
  warned.add(name);
  console.warn(`v2.1 board: ${name} is set but is not a value this build reads, so the board leaves it out`);
}

function minutesOf(text) {
  if (!/^[0-9]{1,4}$/.test(text)) return null;
  const n = Number(text);
  return n >= 1 && n <= MAX_MINUTES ? n : null;
}

function percentOf(text) {
  if (!/^[0-9]{1,2}(\.[0-9]{1,2})?$/.test(text)) return null;
  const n = Number(text);
  return n > 0 && n <= MAX_PERCENT ? n : null;
}

/**
 * `{late_entry_minutes?, stop_cap_pct?}` as the operator stated them, or
 * `null` when nothing readable is set.
 */
function liveExecution(env = process.env) {
  const out = {};
  const read = [
    [ENV_LATE_ENTRY, 'late_entry_minutes', minutesOf],
    [ENV_STOP_CAP, 'stop_cap_pct', percentOf],
  ];
  for (const [name, key, parse] of read) {
    const raw = env[name];
    if (raw === undefined || raw === null) continue;
    const text = String(raw).trim();
    if (text === '') continue;
    const value = parse(text);
    if (value === null) leftOut(name);
    else out[key] = value;
  }
  return Object.keys(out).length ? out : null;
}

/**
 * `payload` with `live_execution` beside it when the operator stated one,
 * and `payload` itself, unchanged, when not.
 */
function withLiveExecution(payload, env = process.env) {
  const note = liveExecution(env);
  return note ? { ...payload, live_execution: note } : payload;
}

/** For tests: forget which unreadable settings were already named. */
function _forgetWarnings() {
  warned.clear();
}

module.exports = {
  ENV_LATE_ENTRY, ENV_STOP_CAP, liveExecution, withLiveExecution, _forgetWarnings,
};
