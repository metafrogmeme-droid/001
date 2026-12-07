'use strict';
/**
 * A count of the bot's writes to the operator's record, for the public copies
 * of it to compare against.
 *
 * `routes/track.js` keeps a five-minute copy of the public track record and
 * of the replay theater's pick, so a burst of visitors does not become a burst
 * of queries. The copy was kept whatever the bot wrote in between, so a close
 * the bot had just delivered stayed off the landing page for up to five
 * minutes. `routes/sync.js` calls `bump()` once each write has landed, and a
 * copy made at another count is not served.
 *
 * A reader takes `current()` BEFORE it queries. A write that lands while the
 * reader is querying then leaves the copy at the older count, so the next
 * visitor reads again instead of being handed a record that predates it.
 *
 * Per process. The website runs as one process; a second one would keep its
 * own copies, each bounded by the same five minutes as before.
 */

let epoch = 0;

function bump() {
  epoch += 1;
  return epoch;
}

function current() {
  return epoch;
}

module.exports = { bump, current };
