/**
 * EVERY FACTUAL CLAIM THE SITE MAKES, IN ONE PLACE, EACH WITH ITS SOURCE.
 *
 * The old site shipped three numbers for one thing. `submission.html` said the
 * engine ran 19 pre-trade checks; README.md says 23 in three separate places
 * with a breakdown; and BTC sat frozen at $72,669 from June 2026 inside a page
 * that read as live. Nobody lied on purpose — the numbers were typed into
 * markup in three files at three times, and markup has no way to disagree with
 * itself out loud.
 *
 * So claims are DATA here, not JSX. Three consequences, all of them the point:
 *
 *   1. A number appears once. Changing it is one edit, not a grep.
 *   2. `source` is required by the type. A claim with no citation does not
 *      compile, which is the cheapest possible enforcement of "say where you
 *      got it".
 *   3. Anything not yet verified is simply ABSENT from this file, and the
 *      components omit what is absent rather than rendering a placeholder.
 *      A marketing page with one fewer statistic is a smaller page; a marketing
 *      page with an invented statistic is a liability.
 *
 * NEVER put a live market price in here. A price is true for seconds, and this
 * file is compiled into static HTML — which is exactly how $72,669 came to sit
 * on a page for three months looking current. Prices come from the live API on
 * the platform, or they do not appear.
 */

export type Claim = {
  /** The sentence as a reader sees it. */
  readonly text: string
  /** Where it was verified. A repo path, a file:line, or a doc reference. */
  readonly source: string
}

export type Stat = {
  readonly value: string
  readonly label: string
  readonly source: string
  /** Shown under the number when the plain figure would overstate. */
  readonly caveat?: string
}

export const SITE = {
  name: 'RUNECLAW',
  /** Overridable at build time via SITE_ORIGIN; see site/prerender.js. */
  origin: 'https://www.humanoid-traders.com',
  tagline: 'The AI trading engine you can talk to.',
  /**
   * "HUMAN-CONFIRMED" WAS HERE AND IT WAS FALSE.
   *
   * The first draft read "Paper by default, risk-gated, human-confirmed". Two
   * of those three survived a check against the code; the third did not.
   *
   *   bot/config.py (then)
   *     auto_confirm_live_enabled: bool = _env_bool("AUTO_CONFIRM_LIVE_ENABLED", True)
   *
   * With that default and `auto_confirm_threshold` at 0.85, a signal clearing
   * the bar placed a real-money order with nobody pressing anything. README.md
   * said "explicit human confirmation before execution" in three places and was
   * wrong in all three. The homepage would have been the fourth.
   *
   * SINCE THEN THE DEFAULT IS OFF (`AUTO_CONFIRM_LIVE_ENABLED`, False), and an
   * autonomous live order also needs an eligibility record for the running
   * strategy (`bot/core/live_eligibility.py`), of which none ships. llms.txt
   * still said auto-confirm "can place live orders without a per-trade human
   * tap" until the repo audit of 2026-11-07. "Human-confirmed" is closer to
   * true now, but the promise below still names only what the defaults decide.
   *
   * What replaced it was the pair that is true on shipped defaults:
   *   bot/config.py  simulation_mode: bool = _env_bool("SIMULATION_MODE", True)
   *   bot/config.py  live_trading_enabled: bool = _env_bool("LIVE_TRADING_ENABLED", False)
   *
   * 9 DECEMBER 2026: "until you switch it on" read as if the visitor could.
   * Since 8 December live trading is admin-only (`LIVE_ADMIN_ONLY`, on by
   * default: a confirm by anyone who is not an operator is a paper fill), so
   * the promise now says who trades live, in the owner's sentence.
   */
  promise:
    'Paper trading for everyone. Live trading is admin-only. Every call is '
    + 'hashed before the market moves, so the record can be checked by someone '
    + 'who does not trust the operator.',
} as const

/**
 * The engine's own numbers.
 *
 * POPULATED ONLY FROM VERIFIED SOURCES. The content-truth audit counts these
 * against `config/risk_manifest.yaml` rather than trusting prose, because prose
 * is what disagreed with itself last time. Until a figure clears that check it
 * does not belong here, and the section that would have shown it renders
 * without it.
 */
export const STATS: readonly Stat[] = [
  // Each value is RE-DERIVED from its source file by site/test/facts_derived.test.js,
  // which fails the build the day the code moves and the number does not. A
  // figure typed here and checked by nobody is the $72,669 shape again.
  {
    value: '9',
    label: 'venue adapters',
    source: 'bot/core/venues.py — the _VENUES table',
    caveat: 'Adapters, not equals: 4 of them place orders, the rest read balances only. Native stop orders and the withdrawal-scope probe exist for Bitget only.',
  },
  {
    value: '6',
    label: 'Guardian surfaces',
    source: 'app/server.js — /flight /stress /sentinel /firewall /escape /intent',
    caveat: 'Each one warns, simulates or proves. None of them moves funds.',
  },
  {
    value: '14',
    label: 'interface languages',
    source: 'app/public/js/i18n.js — the LANGS table',
  },
  {
    value: '34',
    label: 'chat languages',
    source: 'bot/utils/i18n.py — _CHAT_LANG_NAMES',
    caveat: 'The model answers in them; the bot’s own card text follows in the fourteen interface languages.',
  },
]

/** Capability claims for the bento grid. Same rule: sourced or absent. */
export const CAPABILITIES: readonly Claim[] = [
  {
    text:
      'Talk to it. The chat reads your portfolio, your risk state, the macro '
      + 'calendar and a live scan through read-only tools, gated by the same '
      + 'permission table as the commands — it cannot reach anything a typed '
      + 'sentence could not.',
    source: 'bot/nlp/chat_tools.py · bot/skills/skill_permissions.py',
  },
  {
    text:
      'Answers stream as they are written, on the web and in Telegram, and '
      + 'every streamed fragment is replaced by the checked final text.',
    source: 'bot/web/user_gateway.py handle_chat_stream · bot/skills/telegram_handler.py TelegramStream',
  },
  {
    text:
      'Every engine call and every Arena trade is hashed at decision time. '
      + 'Daily Merkle roots and per-call receipts you can re-derive in your own '
      + 'browser.',
    source: 'app/lib/callseal.js · app/routes/roots.js · /provable on the platform',
  },
  {
    text:
      'Paper first. A virtual account with live prices and liquidation '
      + 'mechanics, competition seasons, and a public board that publishes '
      + 'percentages and counts, never account balances.',
    source: 'app/routes/arena.js · app/test/mcp_public_records.test.js',
  },
  {
    text:
      'Paper trading for everyone. Live trading is admin-only: with '
      + 'LIVE_ADMIN_ONLY on, the default, a confirm by anyone who is not an '
      + 'operator is a paper fill, whatever keys they link.',
    source: 'bot/config.py LIVE_ADMIN_ONLY · bot/core/exchange_credentials.py',
  },
  {
    text:
      'Guardian: Flight Recorder, Stress Lab, Risk Sentinel, Transaction '
      + 'Firewall, Escape Agent and Intent Compiler. They warn, simulate and '
      + 'prove; none of them moves funds.',
    source: 'app/server.js page routes · docs/ROADMAP.md §5',
  },
  {
    text:
      'Built for other agents too: an MCP server, public read-only endpoints, '
      + 'an ERC-8257 tool manifest and an ERC-8004 identity.',
    source: 'bot/mcp/server.py · app/routes/mcp.js · app/routes/tool8257.js',
  },
  {
    text:
      'Fourteen interface languages, and a chat that answers in thirty-four.',
    source: 'app/public/js/i18n.js LANGS · bot/utils/i18n.py _CHAT_LANG_NAMES',
  },
]

/**
 * Things the site must never assert.
 *
 * Kept in the code rather than in a doc because a doc is not consulted while
 * writing a headline. `docs/ROADMAP.md` marks these gated or vision-only, and
 * `docs/TOKEN_ROADMAP.md` opens: the token is minted but not launched, and no
 * sale has run. The ticker stays off this site; the web app's /token page
 * carries the mint address, the locks and the multisig.
 */
export const MUST_NOT_CLAIM: readonly string[] = [
  '$RCLAW token, staking, fee discounts, or any token-dependent reward',
  'agent vaults (ERC-4626) or any deposit-taking product',
  'DAO governance or on-chain performance-fee splits',
  'copy-trading revenue share, marketplace billing, or creator earnings',
  'idle-margin yield as anything but a read-only rate display',
  'a completed independent security audit',
  'any live market price baked into the page',
] as const

/**
 * BotChainSeal on BOT Chain, re-read 6 November 2026.
 *
 * The homepage quotes this object. The two Anchored transactions are named
 * because they are specific receipts, not a live count. A later anchor shows
 * up on the explorer and is not added here by itself.
 *
 *   https://scan.botchain.ai/api/v2/addresses/0x2554160560747dF51873171FBD838bbDEEdf9093/logs
 *     Anchored 0x7627bf71… (evidence file) and Anchored 0x2a6e494d… (first
 *     receipt), both sender 0xd229…, plus the deploy PublisherSet and
 *     OwnershipTransferred. next_page_params null.
 *   https://bohr-seal-verify.vercel.app/mainnet answered 200 the same day.
 *     The page hashes a file in the browser and reads the contract. It does
 *     not upload the file and it does not ask for a wallet.
 *
 * Somnia Tokyo testnet is chain id 50383. That is where the session in the
 * evidence file ran. BOT Chain mainnet is chain id 677. That is where the
 * hash of the file was stored. They are not the same network.
 *
 * botchain.ai and scan.botchain.ai are BOT Chain's. This file only links to
 * them.
 */
export const BOT_CHAIN = {
  site: 'https://botchain.ai',
  explorer: 'https://scan.botchain.ai',
  chainId: '677',
  somniaChainId: '50383',
  name: 'BotChainSeal',
  address: '0x2554160560747dF51873171FBD838bbDEEdf9093',
  ownerPublisher: '0xd229cab8bE1a674802DA9Fa847CFEdD7eAb7f11F',
  deployTx: '0xc40e34faa530d2318c6658681471fb64cb2a5a6c4382fbe082066a5d16ca9640',
  receiptTx: '0x2a6e494dad3eb2798433d683cba83ac94fb9bb2a8dfe8f75d8a775d6befb57ed',
  evidenceTx: '0x7627bf71be3f1b54403ba88b9f901deeaa9ca5970374172b8361cd225fa58d5f',
  verifier: 'https://bohr-seal-verify.vercel.app/mainnet',
  readOn: '6 November 2026',
} as const

export const BOT_CHAIN_FLOW = [
  {
    title: 'Somnia testnet session',
    detail: 'Chain id 50383. One confirmed fill. The session ended early.',
  },
  {
    title: 'Evidence JSON',
    detail: 'A file that records that session. Not the session itself.',
  },
  {
    title: 'Keccak-256 hash',
    detail: 'The publisher hashed this file. Only the hash went on chain.',
  },
  {
    title: 'BOT Chain commitment',
    detail: 'Chain id 677. The contract stores the hash, not the file.',
  },
  {
    title: 'Read-only check',
    detail: 'No wallet and no signature.',
  },
] as const
