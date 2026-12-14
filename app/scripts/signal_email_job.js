#!/usr/bin/env node
'use strict';
/**
 * Mail the public signals the bot sent to the members who switched signal
 * email on and confirmed their address (lib/signal_mail.js says who, when
 * and how many).
 *
 *   SIGNAL_EMAIL_ENABLED=1 node app/scripts/signal_email_job.js
 *   SIGNAL_EMAIL_ENABLED=1 node app/scripts/signal_email_job.js --dry-run
 *
 * OFF BY DEFAULT. Unless SIGNAL_EMAIL_ENABLED is 1 or true, the run reads
 * nothing, sends nothing and exits 0, and the website stores no signals to
 * mail. This repository schedules nothing: no timer in the web process, no
 * crontab. Who runs it, how often (about every 5 minutes suits a signal),
 * and when the flag goes on are the owner's call.
 *
 * Run it where the website's settings are: it reads the same .env and the
 * same secrets vault server.js does (DATABASE_URL, SMTP_*, PUBLIC_ORIGIN or
 * APP_BASE_URL, BOT_SYNC_SECRET for the unsubscribe link), before loading
 * anything that reads them.
 *
 * --dry-run counts who would be mailed and claims and sends nothing.
 *
 * Prints counts, never an address. Exit codes, as the onboarding job:
 *   0  done (or switched off)
 *   1  ran, but some members could not be read, or a send or a claim failed
 *      and the run stopped there; the rest stay unclaimed for the next run
 *   2  could not run: no MySQL database, no relay or From, no https public
 *      origin, no key for the unsubscribe link, or the signals or the
 *      switches could not be read. Nothing was claimed or sent.
 */

/**
 * @param {string[]} argv
 * @param {{db?: object, env?: object, now?: Date, out?: function, runOnce?: function}} [deps]
 *   Injected so the exit codes are driven by tests rather than grepped.
 */
async function main(argv = process.argv.slice(2), deps = {}) {
  const env = deps.env || process.env;
  const out = deps.out || ((line) => console.log(line));
  const signalMail = require('../lib/signal_mail');
  if (signalMail.flagOn(env) !== true) {
    out('signal email: SIGNAL_EMAIL_ENABLED is off; nothing read, nothing sent.');
    return 0;
  }
  const db = deps.db || require('../db');
  if (db.backend() !== 'mysql') {
    out('signal email: could not run: no MySQL database (DATABASE_URL), so there is no member to read.');
    return 2;
  }
  const dryRun = argv.includes('--dry-run');
  const r = await (deps.runOnce || signalMail.runOnce)({
    pool: db.pool, now: deps.now || new Date(), env, dryRun,
  });
  if (!r.ran) {
    out(`signal email: could not run (${r.reason}): ${(r.problems || []).join(', ') || 'switched off'}`);
    return r.reason === 'flag_off' ? 0 : 2;
  }
  out(`signal email${dryRun ? ' (dry run)' : ''}: ${JSON.stringify(r.counts)}`
    + (r.stopped ? `; stopped: ${r.stopped}` : ''));
  // A member who opted out between the read and the send is not trouble.
  const trouble = Object.keys(r.counts.not_sent || {}).filter((reason) => reason !== 'opted_out');
  return (r.counts.unreadable || 0) > 0 || r.stopped || trouble.length ? 1 : 0;
}

if (require.main === module) {
  // The same start-up order as server.js: the .env first, then the secrets
  // vault for anything still missing, and only then the modules that read
  // the environment when they load (db.js, the mailer).
  try { require('../lib/env_file').loadEnvFile(); } catch (e) { /* absent is ordinary */ }
  try { require('../lib/secrets_vault').restoreFromVault(); } catch (e) { /* fail-open, as at boot */ }
  main().then((code) => process.exit(code)).catch((err) => {
    console.error(`signal email: could not run: ${err && err.name}`);
    process.exit(2);
  });
}

module.exports = { main };
