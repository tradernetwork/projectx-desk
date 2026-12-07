# Connecting an AI agent

The desk gives an agent three things: a plain-text digest of everything it knows, an MCP server with read and sizing tools,
and the ability to **stage** a ticket for a human to review. It does not give an agent a way to place, flatten, cancel or
clear a halt. Read [LIMITATIONS](LIMITATIONS.md) for the honest boundary (an agent with a shell on the same machine is not
bounded by the MCP server).

## Connect over MCP

The MCP server is off until you set a strong token (32+ characters, no placeholder words). It mounts at `/mcp/` on the desk's
port. The trailing slash matters.

```bash
export PX_MCP_TOKEN=$(openssl rand -hex 32)
./run_dev.sh            # on the mock; run_dev.sh makes a throwaway token for you and prints the connect command
```

Claude Code:

```bash
claude mcp add --transport http projectx http://127.0.0.1:8613/mcp/ --header "Authorization: Bearer $PX_MCP_TOKEN"
```

Any MCP HTTP client (change the port if you set `CHART_PORT`):

```json
{ "mcpServers": { "projectx": { "type": "http", "url": "http://127.0.0.1:8613/mcp/",
  "headers": { "Authorization": "Bearer <PX_MCP_TOKEN>" } } } }
```

Foreign Host or Origin headers get a 403, so clients must use `127.0.0.1:<port>`, `localhost:<port>`, or a name in `PX_ALLOWED_HOSTS`.
The default port is `CHART_PORT` (8600); `./run_dev.sh` uses 8613.

Hermes Agent (on the same machine as the desk):

```bash
echo 'PX_MCP_TOKEN=<the token>' >> "$(dirname "$(hermes config path)")/.env"      # the ACTIVE profile's .env
hermes mcp add projectx --url http://127.0.0.1:8600/mcp/ --auth header            # or edit the profile's config.yaml:
```
```yaml
mcp_servers:
  projectx:
    url: http://127.0.0.1:8600/mcp/
    headers:
      Authorization: "Bearer ${PX_MCP_TOKEN}"
```

`hermes config path` prints the active profile's file; a different profile has its own `config.yaml` and `.env`, and editing the root one does
nothing. Check with `hermes mcp test projectx` (it should list 13 tools). Keep the token out of the config file and out of shell history.

## Tools

| Tool | What it does |
|---|---|
| `get_digest`, `get_state` | the whole desk as text or JSON |
| `get_respect` | which levels each timeframe has been respecting (history, not a forecast); read-only |
| `get_positions`, `get_orders`, `get_quote`, `get_bars`, `search_contracts`, `get_risk_status` | reads |
| `size_trade` | what size the desk would allow for an idea; stages nothing, always rounds down |
| `preview_order` | **stages** a ticket for a human to review and place. Returns the readback or the checks that failed. |
| `get_trade_memory` | the trader's trade memory (`data/memory/trades.md` under `PX_MEMORY_DIR`) as capped text: counts, sample sizes, hold times, habit counts, last trips. **Dollar figures are replaced with `[$ withheld]`** unless `PX_MCP_MEMORY_DOLLARS=1`. `file="notes"` (the hand-written `notes.md`) is refused unless `PX_MCP_MEMORY_NOTES=1`. Output is capped at `PX_MCP_MEMORY_MAX` characters (default 20000, 1000 to 100000). Switches are on only for exactly `1`. Facts, not advice; no path comes from the caller. |
| `halt` | freezes new opens. Only a human can clear it. |

`search_contracts` returns only `id`, `name` (an uppercase code, or one derived from the id), `tick` and `tick_value`. `get_quote`,
`get_bars` and `search_contracts` emit only finite numbers and timestamps the desk re-formats, never raw gateway text. `preview_order`
is refused (`ui_ticket_pending`) while a ticket staged at the desk is waiting.

There is no place, flatten, cancel or clear-halt tool, and the tool list is pinned by a test.

## Plain HTTP

`GET /ai/digest` (text), `GET /ai/state` (JSON), `GET /llms.txt` (what an agent may and may not do). Query:
`?contract=CON.F.US.MES.Z26&side=long&risk_pct=0.03&stop_k=1.5` (`&stream=1` removes dollar figures). Without `contract`,
most price and sizing lines read `NA`.

## The Ask box (chat on the desk page)

A floating Ask button, shown only when `PX_CHAT_URL` is set and hidden in stream mode. It relays one typed question per
request (`POST /api/chat`, the same Origin + JSON + CSRF gate as every desk POST) to `scripts/deskagent.py serve`, a separate
`claude -p` process that runs in the checkout with a headless browser on the desk. That agent is read-only: Read, Grep and Glob
plus navigate, snapshot, screenshot, console and network. Bash, Edit, Write, click, type and evaluate are denied, and so are
`.env*`, `data/agent_token` and the `data/*.json` and `*.db` files. It reads the live page and `/ai/digest` per question, so
its answer is as fresh as the desk; the reply is plain text and is not streamed (about 40 s, the box shows a counter). It has
no path to the guard: it cannot place, cancel, flatten or clear a halt, and it is not a second MCP.

### No Claude subscription? Pick another AI

The gear in the Ask box opens a provider picker (`static/llmsetup.js`, backed by `llm_providers.py`, `llm_config.py`, `llm_chat.py`).
The desk detects what is on the computer (installed CLIs by name, Ollama, LM Studio; it runs nothing to do that) and offers
OpenRouter, OpenAI, Venice, the Anthropic API, Ollama, LM Studio, any OpenAI-compatible endpoint, or the installed Claude.
Only the installed Claude (via `deskagent.py`) can see the live page; an HTTP provider is text only: it gets fixed desk rules plus
the stream-mode `/ai/digest` and answers from that, with no tools and no images. The key goes in a password box once, is stored in
`data/llm_config.json` (mode 0600), is sealed to that provider and address, and is never shown or returned again. OpenRouter also has
a sign-in button. Its callback listener binds a FIXED loopback port, `PX_LLM_CALLBACK_PORT` (default `8765`, the same port
[ROBINHOOD.md](ROBINHOOD.md) uses, so one tunnel serves both sign-ins; `0` = ephemeral, the old behaviour). If the port is taken the
sign-in refuses with `port_busy` (the desk log names the port and the variable) instead of picking another port.

On a headless desk (venus) the redirect lands on `localhost` of the computer whose BROWSER you sign in with, so forward that port
from the laptop to the desk BEFORE pressing the button, and keep the tunnel open until the desk says signed in:

```
ssh -N -L 8765:localhost:8765 <desk-host>        # on the laptop; use your PX_LLM_CALLBACK_PORT if you changed it
```

Then open the sign-in link the desk shows in the LAPTOP browser. `ExitOnForwardFailure=yes` (`-o ExitOnForwardFailure=yes`) makes
ssh quit instead of silently running without the forward when 8765 is already taken on the laptop. Or skip the sign-in and paste a key.
Replies are redacted for secrets, and linted (wording that reads like advice) and grounded (numbers not in the digest) as soft flags
that never block a reply. Env: `PX_LLM_CONFIG`, `PX_LLM_KEY` (headless override, hosted providers only), `PX_LLM_CALLBACK_PORT`,
`PX_LLM_EXPERIMENTAL=1` (shows the Hermes CLI card).

COST CEILING (hosted providers): `llm_providers.price_ok(slug, price)` is a pure, fail-closed check that a model costs at most $1.50
per million tokens (the larger of the prompt and completion price from OpenRouter's public `GET /api/v1/models`, parsed by
`openrouter_prices`). Unknown, missing, negative or unparsable prices fail. `PX_LLM_PRICE_CEILING_OVERRIDE=off` bypasses it and
every bypass is logged at WARNING. It is ENFORCED where a model is chosen and where it is used (`llm_prices.py`):

- `llm_config.save` refuses a hosted model (OpenRouter, OpenAI, Venice, Anthropic) whose price is over the ceiling (`price_over`) or
  not known (`price_unknown`); the message names `PX_LLM_PRICE_CEILING_OVERRIDE`. `llm_config.resolve` returns nothing for a stored
  choice that no longer passes (the Ask box goes off and `GET /api/llm/config` says `price_blocked`), so a model that was saved
  before the ceiling existed, or whose price rose, is not asked either.
- Prices come from a cache file, `data/llm_prices.json` (`PX_LLM_PRICES`), read offline. Neither `save` nor any route handler makes
  a request for it. Refresh it with `python -m projectx_desk.llm_prices` (one public GET, no key). The desk also starts that refresh
  on a background thread, without waiting for it, when a save was refused for an unknown price and when an OpenRouter sign-in
  starts (at most once a minute; `PX_LLM_PRICE_REFRESH=0` turns that off). First use on a new checkout: run the refresh once, or
  save twice a few seconds apart.
- Only OpenRouter has a price list the desk can read. An OpenAI, Venice or Anthropic model has a known price only if you write it
  into the cache file yourself under that provider's id (`{"prices": {"openai": {"gpt-4.1-mini": "0.60"}}}`, USD per million
  tokens; a refresh keeps it); otherwise it is unknown and refused unless the override is set. Nothing is guessed from OpenRouter's
  list. Ollama, LM Studio, a custom endpoint, a self-hosted Hermes and the installed CLIs are not priced.

### An installed CLI as the brain (`llm_cli_brain.py`)

Saving `claude_cli` (or `hermes_cli`, only with `PX_LLM_EXPERIMENTAL=1`) in the picker makes the Ask box run that CLI itself, through
one runner, instead of the `deskagent.py` relay: text only, the same fixed rules and stream-mode digest as an HTTP provider, no
images, no browser, no session memory. With NOTHING saved the Ask box still uses the relay (`PX_CHAT_URL`) when it is configured, so
press "Stop using it" on the CLI's card in the picker to get the page-reading agent back.

- The binary is found by a PATH walk (absolute entries, exact name), never through a shell. The command is an argument list of
  constants; the question and the digest go in on stdin, never on the command line, and the exact argv is logged
  (`px.llm_cli_brain`), with no prompt content in it.
- Claude runs as `claude -p --output-format json --system-prompt <fixed text> --tools "" --strict-mcp-config
  --disable-slash-commands --no-session-persistence --max-budget-usd 0.50`: no built-in tool, no MCP server, one model turn.
  Hermes runs as `hermes chat --query-file - -Q --max-turns 1 --ignore-rules`. Hermes has NO verified switch that turns its own
  tools off, which is why it stays experimental: you are responsible for what that install can do.
- The child gets an empty temp directory as cwd and an allowlisted environment (PATH, HOME, locale, XDG, `HERMES_HOME`,
  `CLAUDE_CONFIG_DIR`): no `PX_*` variable and no provider key, so it uses its own signed-in login and never sees the desk's tokens.
- 120 s hard timeout, 1 MB output cap, one question at a time, killed (with its children) on timeout or when the request is
  cancelled. The result is typed: `ok`, `text`, `error_kind` (`missing_binary`, `timeout`, `nonzero_exit`, `malformed_output`,
  `auth_failure`, `gate_denied`, `cancelled`, `busy`, `bad_request`). The Ask box shows `cli_missing`, `timeout`, `cli_failed`,
  `bad_reply` or `unauthorized`; the CLI's own output is never shown or logged on a failure. Anything that is not positively a good
  reply is an error.
- `tests/test_brain_no_order_path.py` pins that no module of this layer can import its way to the guard, the client, the hubs, the
  MCP server or the app, that none names an order action, and that no file outside the two guards builds an order payload. Its
  docstring lists what a static check cannot see.

## Health check: `scripts/doctor.py`

`.venv/bin/python scripts/doctor.py` is read-only (no file written, no ticket, no broker, no network) and prints one PASS / FAIL /
MISSING / SKIP line per check: the MCP tool surface against the pinned `EXPECTED_TOOLS`, the bearer tokens through
`weak_token_reason` (reason only, never the value), 0600 modes for `.env.projectx`, `data/llm_config.json` and `data/agent_token`
(an absent file is MISSING, a loose mode is FAIL), and disk headroom (`--min-free-gb`, default 1). `--llm-test` adds one keyless
`GET https://openrouter.ai/api/v1/models` to check the configured OpenRouter model exists and passes the cost ceiling. Exit 1 on any FAIL.

## Talking to the Ask box over AG-UI

`POST /api/ag-ui` exposes the same Ask box as an [AG-UI](https://docs.ag-ui.com) event stream (`text/event-stream`, one
`data: <json>` frame per event). It is a TEXT-ONLY subset: `RUN_STARTED`, `TEXT_MESSAGE_START`, `TEXT_MESSAGE_CONTENT` (the reply in
chunks of about 80 characters), `TEXT_MESSAGE_END`, then `RUN_FINISHED`, or `RUN_ERROR` with a fixed `code` (never provider text).
The lint and ungrounded soft flags ride in one `CUSTOM` event named `px.reply_flags`. There are no tool calls and no state sync.

The body is a RunAgentInput, but only `threadId`, `runId` and `messages` (role `user` or `assistant`, string `content`) are read.
The last user message is the prompt, exactly as `/api/chat` takes it; `tools`, `state`, `context` and `forwardedProps` are ignored and
never forwarded. Limits: 64 KB, 50 messages, 2000 characters. A busy box is HTTP 429. Not registered in `PX_RECORD_ONLY`.

Same Origin + JSON + CSRF gate as every desk POST (`GET /api/csrf`, header `x-px-csrf`). A standalone AG-UI client such as a
stock `HttpAgent` cannot send that header on its own, so this works from the desk's own page and from clients that can set it;
it is not a drop-in endpoint for arbitrary AG-UI clients. Code: `projectx_desk/agui.py`, `tests/test_px_agui.py`.

## Reading the digest

One idea per line, fixed key order, `KEY: k=v`, enums uppercase, units suffixed (`pt` points, `t` ticks), `NA` for unknown.
`NA` means unknown, not zero. Stale or missing data (`FEED` down, `seeded=NO`, large `age_s`) means do not suggest an entry.

Key lines: `MODE`, `FEED`, `CONTRACT`, `QUOTE`, `VWAP`, `SESSION`, `IND` (ATR, ADX), `EMA`, `LEVEL` (reaction history with a
random-line baseline), `SIZE_*` (the size and `SIZE_WHY` reasons), `TICKET`, `KPI`, `BEHAVIOR`, `MANAGE` and
`MANAGE_SUGGEST` (open R and stop suggestions), `TRADE`, `RISK_*`, `FLOW` (real buy and sell volume from the trade tape, with `INCOMPLETE` where the tape was not being received), `CALLOUTS` and
`CALLOUT_n` (analyst futures callouts: numbers and enums only, never their text), `GEX`, `POS`, `ORD`, `ACTIONS`, `RULE`. `SIZE_STOP`, `SIZE_TARGET` and
`SIZE_IF_STOPPED` show whether the stop was tucked beyond a respected level, the nearest respected level at 1R or better with its R:R, and the room left
if the stop fills.

All numbers below come from the bundled mock gateway: synthetic data, not a result.

### Idle, with `?contract=CON.F.US.MES.Z26&risk_pct=0.05`

```
PXDESK v1 asof=15:39:09CT
MODE: engine=READY trading=ON mcp_place=OFF account=SIM bracket=POSITION
FEED: market=UP user=UP seeded=YES market_age_s=0.1
CONTRACT: root=MES tick=0.25 tickval=1.25 active=YES
QUOTE: last=5000 bid=5000 ask=5000.25 age_s=0.1
VWAP: 4993.04 vs_last=+6.96pt side=ABOVE
SESSION: hi=5001.25 lo=4988.25 volume=192397
IND: atr_5m=0.9pt atr_pctile=100 adx_5m=55.89
EMA: stack=BULL 8=5000.05 21=4998.75 34=4997.51
LEVEL: EMA8 5000.05 -0.05pt BELOW tested=8 held=7 failed=1 neutral=0 hold_rate=87.5% random_lines=88%(n=25) verdict=NOT_DISTINGUISHABLE last=BOUNCE 2bars_ago
LEVEL: EMA21 4998.75 +1.25pt ABOVE tested=4 held=3 failed=1 neutral=0 hold_rate=75% SMALL_SAMPLE random_lines=82.8%(n=29) verdict=TOO_FEW_TESTS last=FAIL 78bars_ago
LEVEL: EMA34 4997.51 +2.49pt ABOVE tested=3 held=2 failed=1 neutral=0 hold_rate=66.7% SMALL_SAMPLE random_lines=73.1%(n=26) verdict=TOO_FEW_TESTS last=BOUNCE 78bars_ago
LEVEL: VWAP 4993.04 +6.96pt ABOVE tested=3 held=3 failed=0 neutral=0 hold_rate=100% SMALL_SAMPLE random_lines=66.7%(n=15) verdict=TOO_FEW_TESTS last=BOUNCE 43bars_ago
RESPECT 15m: ema21 held=7/11 hold_rate=64% placebo=41% p=0.0712 fdr=NO verdict=NOT_DISTINGUISHABLE stable=NA price=4998.75 (tested=11 family=118) SMALL_SAMPLE
RESPECT_NOTE: RESPECT is history of how price reacted to each level, not a forecast.
SIZE_INPUT: side=LONG risk_pct=5 stop_atr=1.5 budget_usd=33.5
SIZE_IDEA: entry=5000.25 stop=4998.75 stop_t=6 stop_pt=1.5
SIZE_WHY: Risk: 1R = 5% of drawdown room = $50.00 (capped by $1,000 loss room)
SIZE_WHY: Cost: $3.34 per MES round turn (2t slippage + $0.84 fees) = 44.5% of 1R; 1:1 needs 72.3% wins after costs
SIZE_WHY: ADX 55.9 >= 20: trending enough, no cut (x1)
SIZE_WHY: ATR in the 100th percentile: volatile, wide stops (x0.67)
SIZE_WHY: After cuts: $33.50 (x0.67)
SIZE_WHY: Stop: 1.5 x ATR 0.90pt = 6t = $7.50 per MES
SIZE_WHY: Risk alone allows 4; cap PX_MAX_QTY_ORDER=1 limits you to 1
SIZE_RESULT: contracts=1 risk_usd=7.5 pct_budget=0.8 binds=MAX_CONTRACTS risk_allows=4 cap=1
SIZE_R: 1R=7.5 2R=15 3R=22.5
TICKET: NONE
KPI: n=0
BEHAVIOR: consecutive_losses=0 cooldown_s=0 locked=NO size_locked=NO
TRADE: NONE
RISK_DAILY: limit=1000 room=1000
RISK_DD: buffer=2000 remaining=1000 binds=DAILY
RISK_OPEN: contracts=0/3 orders_today=0/10
GEX: status=UNAVAILABLE
GEX_NOTE: positioning not targets; flip is regime boundary
POS: NONE
ORD: NONE
FILLS_TODAY: 0 pnl_day=0
ACTIONS: stage=ENABLED place=NEEDS_TICKET
RULE: agent reads and stages; the operator places. Voice never confirms.
NOTE: GEX marks positioning, not targets; the flip is a regime boundary, not a forecast.
```

Since 2026-10-23 the digest also carries a `BIAS:` line, advisory trend context and **not a signal** (never backtested; see [DECISIONS](DECISIONS.md) Rounds 17 and 18).
The format, shown with a real read from a simulated account (not the practice market above):

```
BIAS: LONG grade=B score=2.28/3.5 agree=4/5 entry=MID 5m=+ 15m=+ 1h=0 vwap=+ flow=+ flags=VOL_HIGH
BIAS_NOTE: advisory trend context, NOT a signal (backtest showed no follow-through edge); entry=PULLBACK means price is near the 21 EMA, EXTENDED means chasing; never sizes or gates an order
```

`entry` is PULLBACK, MID, EXTENDED or THROUGH_EMA; `flags` can include DISSENT, EXTENDED, STRETCHED, EXTENDED_RSI, THROUGH_EMA, RANGING, VOL_HIGH, VOL_EXTREME, OPEN_CHOP and FLOW_NA.
An agent should read it as context and must never treat the letter as a reason to stage.

### Mid-trade (excerpt of the lines that change)

```
QUOTE: last=5004.5 bid=5004.5 ask=5004.75 age_s=0.2
TICKET: NONE
KPI: n=0
BEHAVIOR: consecutive_losses=0 cooldown_s=0 locked=NO size_locked=NO
MANAGE: LONG 1 avg=5000.25 last=5004.5 stop=4997.25 open_R=1.42 (stops only tighten)
MANAGE_SUGGEST: BREAKEVEN 5000.5 valid=YES recommended=YES (entry plus one tick)
MANAGE_SUGGEST: ATR_TRAIL 5002.5 valid=YES recommended=NO (2 ATR from last)
MANAGE_SUGGEST: EMA21_TRAIL 4998.5 valid=YES recommended=YES (a quarter ATR beyond EMA21)
TRADE: state=PLACED acked=YES side=LONG size=1 filled=1 entry_ref=5000.25 stop=4997.25 stop_state=ACKED
POS: LONG 1 CON.F.US.MES.Z26 @ 5000.25
ORD: SELL STOP 1 CON.F.US.MES.Z26 stop=4997.25 limit=NA tag=OWN
FILLS_TODAY: 1 pnl_day=-0.37
```

## Rules for agents working on this repo

Read [AGENTS.md](../AGENTS.md). In short: do not add a second order path, do not widen the MCP tool list, keep
`tests/test_px_guard_pin.py` green, never commit real credentials, account numbers, balances or screenshots of a real account.
