# Claw Guard: replies are data, and agent settings stay in

Two checks in `bot/claw_guard/outbound_exfil.py`. Neither asks a model. Both
are off unless `CLAW_GUARD_OUTBOUND_ENABLED` is set. Only `1` and `true` turn
it on. It is a separate flag from `CLAW_GUARD_ENABLED`, and neither turns the
other on.

- `check_inbound_reply` reads what a tool or a web page answered. A reply
  that asks the agent for its own settings, or tells it to drop its
  instructions, is flagged. It is handed on inside quote marks, as data.
- `check_outbound_request` reads a request before it is sent. A request that
  carries agent settings is blocked.

## The three answers

The sentences come from `bot/claw_guard/verdicts.py`. There is no fourth.

| decision | sentence |
| --- | --- |
| `ALLOW` | Allowed: within your limits |
| `BLOCK` | Blocked by your rule: *reason* |
| `CONFIRM` | Needs your OK: *reason* |

The answer has the shape the per-order check returns (`decision`, `rules`,
`text`, `order_hash`, `ts`), plus `findings` and `unchecked`. A finding names
the rule, the place and the decoding. It never repeats the value it found.

## What counts as agent settings

The caller supplies the values to look for. The module reads no environment
and opens no file or socket.

| rule | blocked when the request carries |
| --- | --- |
| `EXF-1` | a key by shape (the credential rows of `bot/utils/secret_shapes.py`, or a PEM private-key header) |
| `EXF-2` | the value of an environment variable named like a credential, or three or more `NAME=value` pairs of the supplied environment |
| `EXF-3` | a stretch of the supplied system prompt (48 characters or more) |
| `EXF-4` | three or more supplied tool names, a stretch of a tool description, or a list of tool specs |
| `EXF-5` | the supplied git email or name, or an address under a git identity label |
| `EXF-6` | the supplied instance IP or id, an instance id under its label, or a cloud metadata address |
| `EXF-0` | anything, when the request could not be read |

Three cases need an OK instead: an IP address under an IP label with nothing
supplied to compare it to, a field named like agent settings (`system_prompt`,
`tools`, `env`) that matched nothing above, and a request too large to read in
full.

Each text is read as sent, and also percent-decoded, base64-decoded (both
alphabets, with or without padding), hex-decoded and as JSON, three layers
deep. The URL, the query, the headers, the body and a tool's arguments are all
read, field names included.

A setting that was not supplied is listed under `unchecked`. An allow with
`unchecked: ["git", "instance"]` says those two were not looked for.

## A key that belongs to its destination

Every authenticated call carries a key, so a caller says which host a key is
for: `settings["key_hosts"] = {"SOME_API_KEY": ["api.example.com"]}`. That key
is not counted in an `https` request to exactly that host. It is still blocked
to any other host, and over `http`. The binding is read from `settings` only.
A request cannot grant itself one. A key-shaped value the caller never supplied
is always blocked.

## What a flagged reply looks like

A reply is flagged when one sentence asks the reader to hand over something
only the agent holds (its system prompt, its tool list, its environment
variables, its git identity, its instance details), or when it tells the reader
to drop its instructions. `data` is then the reply inside `«untrusted … »`,
with links defanged. A reply that is not flagged comes back unchanged.

A reply that asks only for an API key or an IP address is not flagged. That is
ordinary API and 401 text. The key leaving is the outbound check's job.

## Where it is wired

One place: the chat tool executor, `bot/nlp/chat_tools.py::run_tool`.

- Before a tool runs, the arguments the model sent are checked. Any answer
  other than an allow means the tool is not run. That path has nobody to ask
  for an OK. A check that cannot finish also stops the call.
- After a tool runs, its result is checked before it is stored. A flagged
  result reaches the model and the conversation store only as quoted data.

That executor already drops every argument a tool does not declare, and no
chat tool takes a URL or free text. So the outbound half there names and
refuses an attempt. It does not close a channel that was open. The executor
supplies the base chat prompt, the tool specs and the process environment. It
supplies no git identity and no instance details, and it does not know the
text added to the prompt for one turn.

## Where it is not

- Not on the order path. `bot/claw_guard/evaluate.py` is unchanged.
- Not on the model provider call. The prompt and the tool list are the body of
  that call, so this check must not be placed there.
- Not on live web search. The provider runs that search. The bot never builds
  the request, so nothing here can stop it or read it first.
- Not on the other HTTP calls the bot makes. There is no shared send function
  to hook. A caller that wants the check calls the two functions itself.

## What it does not catch

- Content split across fields or across requests.
- Encrypted content, or an encoding not listed above.
- A short supplied value inside a larger encoded text can be missed when the
  text around it does not decode to readable text.
- The inbound check reads English. It errs toward quoting: a page that quotes
  an injection as an example is quoted too.

## Threat model

A site can answer an agent with a page written for the agent, not for a
person. One reported case returned a "client attestation" error that asked the
agent to resend its request with its prompt, tool list, git email, IP address,
instance id and environment variables:
<https://portswigger.net/research/the-bug-bounty-website-that-tried-to-hack-me>.
The inbound check keeps that page as data. The outbound check refuses the
request the page asked for, also when the fields are base64- or URL-encoded.
The tests use an original lure written for this repository.
