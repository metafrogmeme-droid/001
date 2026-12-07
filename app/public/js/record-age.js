/**
 * How old the newest close on a record is: read once, printed one way.
 *
 * THE HERO SHOWED A 54-DAY-OLD RECORD AS IF IT WERE CURRENT. The landing
 * page's proof strip printed the record's counts and rates with nothing about
 * when its newest close happened, and `/track` printed "updated <now>" over
 * the same figures. Both read the same payload, so the server reads the age
 * once (`routes/track.js` publishes `stats.last_close_age_days`) and both
 * pages print it with `lastCloseText` from this file, so the two cannot say
 * different things about the same record.
 *
 * UTC CALENDAR DAYS, the calendar the hero prints its window in: "today" is
 * the newest close's UTC date and "1 day ago" the UTC date before it. Elapsed
 * 24-hour periods would print "today" beside a window whose last date is
 * yesterday's.
 *
 * ABSENT IS NOT TODAY. A missing or unreadable close time is `null`, and the
 * sentence for `null` is the empty string, so a page leaves the line out
 * rather than calling the record fresh. A close time more than `SKEW_MS`
 * ahead of the clock is not a past close either (a clock or time-zone fault)
 * and is `null` too. Within it, two hosts' clocks disagree, and the close is
 * today.
 *
 * Served to the browser as `window.RecordAge`, and required by the server.
 */
(function (root) {
  'use strict';

  var DAY_MS = 86400000;
  var SKEW_MS = 10 * 60 * 1000;

  // Epoch milliseconds, or null when `v` is not a readable instant.
  function instant(v) {
    var t = NaN;
    if (v instanceof Date) t = v.getTime();
    else if (typeof v === 'number') t = v;
    else if (typeof v === 'string') t = Date.parse(v);
    return Number.isFinite(t) ? t : null;
  }

  function utcDay(t) {
    var d = new Date(t);
    return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate()) / DAY_MS;
  }

  /** Whole UTC calendar days from `lastCloseAt` to `now`; null when unreadable. */
  function closeAgeDays(lastCloseAt, now) {
    var t = instant(lastCloseAt);
    var n = instant(now);
    if (t === null || n === null) return null;
    if (t > n + SKEW_MS) return null;
    return Math.max(0, utcDay(n) - utcDay(t));
  }

  /** The sentence for an age; '' for anything that is not one. */
  function lastCloseText(days) {
    if (typeof days !== 'number' || !Number.isInteger(days) || days < 0) return '';
    if (days === 0) return 'last close today';
    return 'last close ' + days + (days === 1 ? ' day ago' : ' days ago');
  }

  var api = { closeAgeDays: closeAgeDays, lastCloseText: lastCloseText, SKEW_MS: SKEW_MS };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.RecordAge = api;
})(typeof self !== 'undefined' ? self : this);
