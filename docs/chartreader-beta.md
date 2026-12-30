# ChartReader beta

Hidden, experimental, and off by default. A person sends one chart picture and
gets back a pattern name, a confidence and one line of reason. Every reply
starts with this line:

    🧪 Experimental ChartReader beta, not trading advice

It reads and answers. It places no trade and creates or changes no signal,
order, alert or bot state. It writes no file.

## Where it is

| door | how |
|---|---|
| Telegram | Send the RUNECLAW bot a photo or an image document. No command. |
| Website | `/chartreader`, an unlisted page: no menu links it, the sitemap does not list it, `robots.txt` disallows it and it says `noindex, nofollow`. Signed-in members only. |

On Telegram a picture is the ChartReader's when the sender is in the beta and
the picture was sent in a private chat. In a group it is claimed only under
the caption `/chartreader`, so the bot does not answer every picture posted
there. An admin's photo **with a caption** is still the operator's vision
chat, as before; an admin who wants a ChartReader read sends the picture with
no caption or with the caption `/chartreader`. The caption
`/chartreader BTC/USDT 4h` passes the symbol and the timeframe to the backend
as hints.

A reply looks like this:

    🧪 Experimental ChartReader beta, not trading advice
    Pattern: Ascending triangle
    Confidence: 72% (model score, uncalibrated)
    Reason: Higher lows pressing into a flat resistance.

The confidence is the model's own score, shown as 0 to 100%. Nobody has
measured how often it is right.

## Switches

All of them are read from the environment. The bot reads its `.env`; the
website reads `web.env`. The two `CHARTREADER_BETA` switches are separate.

| variable | where | default | meaning |
|---|---|---|---|
| `CHARTREADER_BETA` | bot | off | On only for `1` or `true`. Off: no Telegram handler is registered and the gateway route answers 404. The bot reads it at startup to register the handler, so a change takes a restart. |
| `CHARTREADER_BETA` | website | off | On only for `1` or `true`. Off: `/chartreader`, its script and `/api/chartreader/predict` answer 404 for everyone. |
| `CHARTREADER_BETA_USERS` | bot | unset | Optional allowlist of Telegram user ids, separated by commas or spaces. Unset: everyone, while the flag is on. Set: only those ids. Set to something with no Telegram id in it: nobody. A website account counts by its linked Telegram id, so a web-only account is outside any allowlist. |
| `CHARTREADER_URL` | bot | unset | The inference backend's base URL (`http://` or `https://`). Unset: every request is answered "Beta backend offline." |
| `CHARTREADER_TOKEN` | bot | unset | Optional bearer token for the backend. A secret: it goes in `.env`, never in git. |
| `CHARTREADER_DAILY_LIMIT` | bot | `10` | Requests per user in any 24 hours. |
| `CHARTREADER_MIN_GAP_SECONDS` | bot | `30` | Seconds between two requests from one user. |

The limits are per user and shared by both doors. They are kept in memory, so
a restart of the bot forgets the counts. A request is counted when the backend
is about to be asked: a refused picture or an offline backend costs nothing,
and a backend that fails still counts. The website also holds one account to
six uploads a minute before the bot is asked.

## Pictures

- JPG, PNG or WebP, decided from the file's first bytes. At most 5 MB.
- The picture is decoded, a sideways photo is turned upright, and the pixels
  are encoded again into a new file. EXIF, text chunks, XMP and colour
  profiles do not survive that.
- The picture is held in memory for the request and is not stored. The log
  line holds the outcome, the SHA-256 of the cleaned picture, the pattern, the
  confidence and the latency. It holds no user id and no caption.

## The inference contract

    POST {CHARTREADER_URL}/v1/chartreader/predict
    Content-Type: multipart/form-data
      image       the picture (required)
      timeframe   optional, for example 4h
      symbol      optional, for example BTC/USDT
    Authorization: Bearer {CHARTREADER_TOKEN}     (only when the token is set)

    200
    {"pattern": "Ascending triangle", "confidence": 0.72,
     "reason": "Higher lows pressing into a flat resistance.",
     "model": "qwen3-vl-4b", "adapter": "chartreader-lora-v0", "latency_ms": 412}

| field | type |
|---|---|
| `pattern` | non-empty string |
| `confidence` | number from 0 to 1 |
| `reason` | non-empty string |
| `model`, `adapter` | non-empty strings |
| `latency_ms` | non-negative integer |

The client (`bot/chartreader/client.py`) gives one attempt 20 seconds. A
timeout, a failed connection or a 5xx is tried once more. A 4xx, a redirect
and a 200 that does not meet the table above are not retried. A redirect is
never followed and no proxy is used. On any failure the person is told one
plain sentence, and never the error's own text.

## The backend

The backend is a Qwen3-VL-4B vision model with a LoRA adapter, served from a
private worker machine. The worker is not exposed publicly: only the bot's
machine reaches it, which is why the website relays a picture through the bot
(`POST /gateway/chartreader/predict`) instead of calling the worker itself.

The backend is not public yet, and `CHARTREADER_URL` ships unset. The beta goes
public only after the model's held-out score clears the bar. That bar and that
decision are made separately and are not part of this feature.

`tools/chartreader_server/app.py` is a reference server for the contract. It
holds no model and no weights, wraps a `predict()` you hand it, and listens on
`127.0.0.1` unless told otherwise:

```bash
python3 tools/chartreader_server/app.py
```

With `CHARTREADER_URL=http://127.0.0.1:8765` the bot then answers every
picture with the stub's fixed reply, which says no model is loaded.

## What holds this

| claim | test |
|---|---|
| the switches, limits, picture rules, client and reply | `tests/test_chartreader_beta.py` |
| Telegram: registered only while on, what it claims, the reply | `tests/test_chartreader_telegram.py` |
| the gateway route | `tests/test_chartreader_gateway.py` |
| no order, signal, risk or config module; no file written | `tests/test_chartreader_places_nothing.py` |
| the reference server and the client agree | `tests/test_chartreader_reference_server.py` |
| the page, its route, unlisted | `app/test/chartreader_beta.test.js` |
