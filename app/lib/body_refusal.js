'use strict';
/**
 * A request body the parser refused is the caller's mistake: answer it 400
 * or 413 with a fixed sentence, and never write its bytes to the log.
 *
 * Until this module, every parser refusal fell through to the generic error
 * handler at the end of server.js, which answered 500 "Internal server error"
 * and logged `err.stack || err.message`. Two things were wrong with that.
 *
 *   THE ANSWER BLAMED THE SERVER. `POST /api/auth/login` with a body that is
 *   not JSON is a client error, and body-parser had already said so: the error
 *   it hands on carries `status: 400` and `expose: true`. An over-limit body
 *   on a route with no cap of its own was a 500 the same way.
 *
 *   THE LOG CARRIED THE BODY. From Node 20 on, V8's JSON.parse message quotes
 *   the start of its input — `Unexpected token 'A', "Authorizat"... is not
 *   valid JSON` — and body-parser's strict-mode error rebuilds the same
 *   message from the original text. So a client that pasted a header block, a
 *   cookie or a half-written login body into a request had its first
 *   characters written to the server log. body-parser also hangs the whole raw
 *   body on the error as `err.body`.
 *
 * TWO REFUSALS ARE ANSWERED HERE, AND ONLY WHEN BODY-PARSER SAYS SO. A body
 * that is not JSON is 400 "Malformed JSON body"; an over-limit body is 413
 * "Payload too large". Each is answered only when body-parser marked the
 * error `expose` (its word that the error is the client's and safe to
 * answer) and gave it the status that type carries. Everything else goes on
 * to the generic 500 untouched, stack and all: our own faults, an error with
 * no known `type`, and the parser's other refusals (an aborted request, a
 * length mismatch, an encoding or charset it cannot read), whose messages
 * name a header value or nothing, never the body.
 *
 * So this handler reads four things off the error and nothing else: `type`,
 * which says which refusal it is; `expose` and `status`, which body-parser
 * already chose; and nothing that holds the request's bytes. `message`,
 * `stack` and `body` are never read here (app/test/a_refused_body_is_a_4xx_
 * and_never_logged checks the source for it, because a driven test can only
 * try the bodies it thought of).
 *
 * The log line says that a body was refused, which refusal, and where: the
 * error's type, the method and the path. The path loses its query string,
 * which can carry a token, and passes through the shared secret-shape table
 * (`secret_shapes`), the one vocabulary for that question; this file does not
 * keep a second.
 */

const { scrubSecrets } = require('./secret_shapes');

/**
 * The two refusals answered, by body-parser's `type`: the status body-parser
 * gives that type, and the sentence the caller is told.
 *
 * Every value is a constant. Nothing from the request reaches the response.
 * The 413 sentence is the one the route caps (routes/panic.js, silent_fee.js,
 * claw_firewall.js, incident_pack.js) already answer, so a client cannot tell
 * which parser refused it.
 */
const REFUSALS = Object.freeze({
  'entity.parse.failed': Object.freeze({ status: 400, error: 'Malformed JSON body' }),
  'entity.too.large': Object.freeze({ status: 413, error: 'Payload too large' }),
});

const PATH_CAP = 160;

/** The request's path for a log line: no query string, no secret-shaped segment. */
function loggedPath(req) {
  const url = String((req && (req.originalUrl || req.url)) || '');
  const bare = url.split('?')[0].split('#')[0];
  return scrubSecrets(bare).slice(0, PATH_CAP);
}

function handler(err, req, res, next) {
  const type = err && typeof err.type === 'string' ? err.type : '';
  const refusal = Object.prototype.hasOwnProperty.call(REFUSALS, type) ? REFUSALS[type] : null;
  if (refusal === null || err.expose !== true || err.status !== refusal.status
      || res.headersSent) {
    return next(err);
  }
  console.warn(`[body] refused ${type} ${req.method} ${loggedPath(req)}`);
  res.set('Cache-Control', 'no-store');
  return res.status(refusal.status).json({ error: refusal.error });
}

module.exports = { handler, REFUSALS, loggedPath };
