'use strict';
/**
 * The v2.1 90m view on the website, behind V21_90M_VIEW_ENABLED in the
 * website's own environment.
 *
 * Off unless the variable is "1" or "true" (trimmed, any case); "yes", "on",
 * a number and an environment that cannot be read are off. Read on each
 * request. The bot has a switch of the same name in its own environment
 * (bot/core/v21_90m/flag.py), and the two are separate: the bot's starts the
 * 90m feed, its Telegram view and the push to this website; this one decides
 * whether the website's 90m doors (routes/v21_90m.js) are public.
 *
 * Off, every 90m door answers 404 with OFF_NOTE, except to the operator
 * (plan admin, read from the database), who gets the view with the banner
 * "Admin preview. Not public." The door is flag_on_for
 * (lib/admin_preview.js), whose reader for this flag is `flagOn` below.
 */

const FLAG = 'V21_90M_VIEW_ENABLED';
const OFF_CODE = 'v21_90m_off';
const OFF_NOTE = 'The 90m view is not on yet.';

function flagOn(env) {
  try {
    const src = env || process.env;
    const v = src[FLAG];
    if (typeof v !== 'string') return false;
    const text = v.trim().toLowerCase();
    return text === '1' || text === 'true';
  } catch (e) {
    return false;
  }
}

// The 4h board's line while the 90m view is public, as /v21 says it on Telegram
// (bot/core/v21_90m/cards.py previous_recipe_line).
const PREVIOUS_RECIPE = 'Previous recipe (4h). The live strategy moved to 90m';

/**
 * The 4h board's answer (routes/signals.js GET /v21), with a `recipe_note`
 * saying it is the previous recipe while this view is public. `liveSince` is
 * asked only then, and names when the 90m recipe went live, from the 90m
 * reading the bot pushed; with none held, or one that cannot be read, the
 * note says no date. Off, the answer handed in is returned as it is, the
 * same object: the 4h board's answer does not change while the view is off.
 */
function withPreviousRecipe(payload, liveSince, env) {
  if (flagOn(env) !== true) return payload;
  let since = null;
  try {
    since = liveSince();
  } catch (e) {
    since = null;
  }
  const when = typeof since === 'string' && since ? ` on ${since}` : '';
  return { ...payload, recipe_note: `${PREVIOUS_RECIPE}${when}.` };
}

module.exports = { FLAG, OFF_CODE, OFF_NOTE, flagOn, withPreviousRecipe };
