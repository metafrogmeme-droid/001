'use strict';
/**
 * A request body the parser refused is the caller's mistake: answer it 4xx
 * with a fixed sentence, and never write its bytes to the log.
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
 * So this handler reads three things off the error and nothing else: `type`,
 * which says which refusal it is; `status`, which body-parser already chose;
 * and nothing that holds the request's bytes. `message`, `stack` and `body`
 * are never read here (app/test/a_refused_body_is_a_4xx_and_never_logged
 * checks the source for it, because a driven test can only try the bodies it
 * thought of).
 *
 * The log line says that a body was refused, which refusal, and where:
 * method, status and path. The path loses its query string, which can carry a
 * token, and passes through the shared secret-shape table (`secret_shapes`),
 * the one vocabulary for that question; this file does not keep a second.
 *
 * Anything else — an error with no known `type`, or one whose status is not a
 * 4xx (raw-body calls an unreadable stream a 500, and it is the server's
 * fault) — goes on to the generic 500 untouched, stack and all.
 */

const { scrubSecrets } = require('./secret_shapes');

/**
 * What a caller is told, by body-parser's `type`. Only refusals the JSON
 * parser can raise are listed: `entity.verify.failed` needs a `verify` option
 * and `parameters.too.many` an urlencoded parser, and this app mounts neither.
 *
 * Every value is a constant. Nothing from the request reaches the response.
 * The 413 sentence is the one the route caps (routes/panic.js, silent_fee.js,
 * claw_firewall.js, incident_pack.js) already answer, so a client cannot tell
 * which parser refused it.
 */
const SENTENCES = Object.freeze({
  'entity.parse.failed': 'Invalid JSON body',
  'entity.too.large': 'Payload too large',
  'request.aborted': 'Request body was not received',
  'request.size.invalid': 'Request body did not match its Content-Length',
  'encoding.unsupported': 'Unsupported content encoding',
  'charset.unsupported': 'Unsupported charset',
});

const PATH_CAP = 160;

/** The request's path for a log line: no query string, no secret-shaped segment. */
function loggedPath(req) {
  const url = String((req && (req.originalUrl || req.url)) || '');
  const bare = url.split('?')[0].split('#')[0];
  return scrubSecrets(bare).slice(0, PATH_CAP);
}

/** The status body-parser chose, when it is a client error; otherwise null. */
function clientStatus(err) {
  const status = err && (err.status || err.statusCode);
  return Number.isInteger(status) && status >= 400 && status <= 499 ? status : null;
}

function handler(err, req, res, next) {
  const type = err && typeof err.type === 'string' ? err.type : '';
  const sentence = Object.prototype.hasOwnProperty.call(SENTENCES, type) ? SENTENCES[type] : null;
  const status = clientStatus(err);
  if (sentence === null || status === null || res.headersSent) return next(err);
  console.warn(`[body] refused ${type} ${status} ${req.method} ${loggedPath(req)}`);
  res.set('Cache-Control', 'no-store');
  return res.status(status).json({ error: sentence });
}

module.exports = { handler, SENTENCES, loggedPath };
