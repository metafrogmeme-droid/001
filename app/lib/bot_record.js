/**
 * What a bot push may do to the agent's record (routes/sync.js).
 *
 * THE EQUITY CURVE IS APPEND-ONLY. `/api/bot/sync` used to delete every
 * equity snapshot and write one, so the public record never held two points
 * from two syncs and had no curve, return or drawdown to show. A reading is
 * now added to the curve, under three rules:
 *
 *   - only a number above zero is a reading. 0, a negative, null and a
 *     string are an account nobody read (lib/equity_basis.js says the same
 *     of a snapshot on the read side);
 *   - a repeat of the last reading, inside five minutes and within 0.01, is
 *     skipped;
 *   - readings older than thirty days thin to the last one of each UTC day.
 *
 * "Last" is newest by `snapshot_at` and then by id. The column is one second
 * wide, so two pushes inside a second tie on it, and every ordered read of
 * the table breaks that tie by id.
 *
 * WHICH ACCOUNT THE RECORD IS. A push may name a `record_source`, stored on
 * each trade row. `BOT_RECORD_SOURCE` pins the one source this site accepts,
 * and a push naming another source, or none, is refused. `record_reset`
 * clears the curve only on the push that changes the source: the one-time
 * cutover from an old account.
 */

const DEDUPE_WINDOW_MS = 5 * 60 * 1000;
const DEDUPE_CENTS = 1;
const KEEP_ALL_MS = 30 * 86_400_000;
const SOURCE_MAX = 40;

/** A number above zero, or null. A numeric string is not a reading. */
function positiveReading(v) {
  return typeof v === 'number' && Number.isFinite(v) && v > 0 ? v : null;
}

const cents = (v) => Math.round(Number(v) * 100);

/**
 * Add `equity` to the user's curve and thin what is older than thirty days.
 * Call it inside the transaction that writes the trades. Returns whether a
 * reading was added.
 */
async function recordEquityReading(conn, userId, equity, now = new Date()) {
  const eq = positiveReading(equity);
  if (eq === null) return false;
  const [last] = await conn.execute(
    'SELECT equity, snapshot_at FROM equity_snapshots WHERE user_id = ? '
    + 'ORDER BY snapshot_at DESC, id DESC LIMIT 1', [userId]);
  if (last.length) {
    const age = now.getTime() - new Date(last[0].snapshot_at).getTime();
    if (age < DEDUPE_WINDOW_MS && Math.abs(cents(last[0].equity) - cents(eq)) <= DEDUPE_CENTS) {
      return false;
    }
  }
  await conn.execute(
    'INSERT INTO equity_snapshots (user_id, equity, snapshot_at) VALUES (?, ?, ?)',
    [userId, eq, now]);
  const [old] = await conn.execute(
    'SELECT id, snapshot_at FROM equity_snapshots WHERE user_id = ? AND snapshot_at < ? '
    + 'ORDER BY snapshot_at ASC, id ASC', [userId, new Date(now.getTime() - KEEP_ALL_MS)]);
  for (const id of surplusSnapshotIds(old)) {
    await conn.execute('DELETE FROM equity_snapshots WHERE user_id = ? AND id = ?', [userId, id]);
  }
  return true;
}

/**
 * The ids to delete from `rows` ({id, snapshot_at}): all but the last
 * reading of each UTC day. A row whose time cannot be read is kept.
 */
function surplusSnapshotIds(rows) {
  const lastOfDay = new Map();
  const dated = [];
  for (const r of rows || []) {
    const t = new Date(r.snapshot_at).getTime();
    if (!Number.isFinite(t)) continue;
    const day = Math.floor(t / 86_400_000);
    dated.push({ id: r.id, day, t });
    const kept = lastOfDay.get(day);
    if (kept === undefined || t >= kept.t) lastOfDay.set(day, { id: r.id, t });
  }
  return dated.filter((r) => lastOfDay.get(r.day).id !== r.id).map((r) => r.id);
}

/**
 * The `record_source` a push names: `{ source }` (null when it names none),
 * or `{ invalid: true }` for anything but a string of 1 to 40 characters.
 */
function readRecordSource(body) {
  const raw = body ? body.record_source : undefined;
  if (raw === undefined || raw === null) return { source: null };
  if (typeof raw !== 'string' || raw.length < 1 || raw.length > SOURCE_MAX) return { invalid: true };
  return { source: raw };
}

/** Whether `BOT_RECORD_SOURCE` is set and `source` is not it. */
function isStaleSource(source) {
  const pinned = String(process.env.BOT_RECORD_SOURCE || '').trim();
  return pinned !== '' && source !== pinned;
}

/**
 * Whether a push naming `source` changes the record's source, given the
 * distinct `source` values on the rows it replaces.
 *
 * No rows: nothing to change from. Rows that all carry NULL: a record
 * written before sources were named, which is the old account at a cutover.
 * Otherwise the named sources decide, and a NULL beside them (a trade event
 * that named none) does not make the record another account.
 */
function recordSourceChanged(priorSources, source) {
  if (source === null || !priorSources.length) return false;
  const named = priorSources.filter((s) => s !== null && s !== undefined);
  return named.length ? named.some((s) => s !== source) : true;
}

module.exports = {
  recordEquityReading, surplusSnapshotIds, positiveReading,
  readRecordSource, isStaleSource, recordSourceChanged,
};
