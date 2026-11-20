# Coach dock: app spec

Status: stage 1. `projectx_desk/coach.py` (pure decision rules) exists and is tested; nothing calls it yet. Roadmap item 7.

## Vision

A coach that lives in a dock on the desk, sees the page the trader sees, and speaks first when it detects a habit the trader has
said they want to break: re-entering right after a loss, adding to a loser, trading against the read, running without a stop,
oversizing, overtrading. It reports facts with plain numbers ("New MES entry 5 min after a loss on MES.") and never grades the idea
or says what to do. The trader can also ask it questions in the dock. It is about habits, not signals.

## Principles

- **Habits over signals, facts over grades.** A nudge is a fixed template with a few numbers. No opinion, no "you should".
- **Read-only by construction.** The coach consumes the `/ai/state` dict and a small event history. `coach.py` imports no guard,
  client, limits, hub, mcp or app (AST pinned in `tests/test_px_coach.py`). No place, flatten, cancel or clear-halt tool, ever.
- **Claude subscription login only.** No API keys. Runs on the trader's own box, LAN only; no cloud VPS.
- **Orders stay with the trader.** The order path (`guard.py`, order routes) is denied by path and by the guard-pin test, not by a prompt.

## Surfaces

1. **Dock**: a panel in the desk where the trader asks and the coach answers, with the current page in view. Sessions pinned by name.
2. **Unprompted nudges**: `coach.decide(state, events, now_ms, limits)` returns at most one `Nudge(kind, key, text, data)`; the dock
   shows it and, if enabled, notify.py-style push sends it with `key` as the tag. Per-kind cooldowns (`COOLDOWN_S`).
3. **Edit tier (later)**: UI files only (no build step), on a branch, tests run, diff shown, trader approves. Python edits queue
   until flat. Behind explicit approval; the guard is never editable by the coach.

## Honesty rules

- No rate or percentage under 30 samples; show the count instead.
- NA is unknown, never zero. A stale quote, a down feed, an unseeded read or a halt means no nudge, not a nudge on a guess.
- Never a balance, account id, order tag, callout text or other free text in any prompt, nudge or log. Only validated roots
  (`^[A-Z0-9]{1,5}$`), LONG/SHORT, BUY/SELL and small integers. A bad value drops the nudge.
- Dollars appear only where the trader's own typed question asks for them, never in an unprompted nudge in stream mode.
- A repeat is suppressed by cooldown; the coach would rather stay quiet than nag.

## Rules in stage 1 (priority order)

| Kind | Fires when | Cooldown |
|---|---|---|
| `NO_STOP` | open position with no covering stop for more than `NO_STOP_S` (30) s | 120 s |
| `SIZE_CREEP` | open contracts above the caller-injected `max_contracts` (absent = silent) | 300 s |
| `SCALE_IN` | a fresh add while open P&L is below zero | 300 s |
| `REENTRY_AFTER_LOSS` | fresh same-contract entry within `REENTRY_MIN` (10) min of a loss | 600 s |
| `AGAINST_BIAS` | fresh entry opposite the LONG/SHORT BIAS read | 600 s |
| `OVERTRADE` | orders today above a soft count (default 10, injectable) | 1800 s |

## Feature outline (each is a testable unit)

1. `decide()` returns None on a stale quote, a down feed, an unseeded read or a halt.
2. `NO_STOP` fires only with proof of how long (an OPEN event) and a readable order list.
3. `SIZE_CREEP` is silent without an injected plan maximum.
4. `SCALE_IN` needs a known negative open P&L; NA is silent.
5. `REENTRY_AFTER_LOSS` matches the same root only.
6. `AGAINST_BIAS` is silent on NA bias.
7. `OVERTRADE` uses the injected soft count, else the default.
8. Cooldown per key; another root's nudge is not suppressed.
9. At most one nudge per call, priority order, deterministic.
10. Event recorder (stage 2): derives OPEN, ENTRY, ADD, LOSS events from fills and positions; read-only, in memory plus an append-only log.
11. Wire `decide()` into a once-a-second background task that only reads (stage 2); a test pins no guard import there either.
12. Dock UI shows the nudge text and dismisses it; text via `textContent` only; hidden in stream mode.
13. Optional push through the existing notifier templates, same hourly caps.
14. Ask box answers from `/ai/state` and the trade memory, with the honesty rules in the system prompt.
15. Nudge log (`data/` jsonl, fixed fields) so a later report can count how often each habit fired; no rate under 30.
16. Weekly habit summary: counts per kind with sample sizes, never advice.
17. Per-kind mute and a global switch, default OFF until the trader turns it on.
18. Edit tier: branch, tests, diff, approval; path denylist covering the guard and order routes.
