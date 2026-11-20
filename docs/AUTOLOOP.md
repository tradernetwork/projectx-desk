# pxloop: autonomous coding loop

`scripts/pxloop.py` is a small driver in the pattern of anthropics/claude-quickstarts "autonomous-coding": an initializer
session turns a spec into `feature_list.json`, then each coding session implements ONE feature in a fresh `claude -p`
context. All state is `feature_list.json` plus git, so no session depends on another's memory. It is the loop; the
sandbox is a px-dispatch worktree on a `hermes/*` branch.

## Run

```
python scripts/pxloop.py init --spec app_spec.txt [--n 40] [--model sonnet] [--out feature_list.json]
python scripts/pxloop.py run  [--max 5] [--model sonnet] [--dry-run] [--list feature_list.json]
```

- `init` sends the spec plus `AGENTS.md` and `docs/ROADMAP.md` to `claude -p` with an "output JSON only" rule. Non-JSON
  gets ONE retry with the parse error appended, then fails loudly. Each feature is
  `{"id","title","description","accepts":[...],"status":"todo"|"done","evidence":""}`; an unknown status becomes `todo`.
- `run` takes the first `todo`, runs a fresh session, then the gate. The gate is
  `env -u PYTHONPATH <venv python> -m pytest -q --deselect <id>` for each id in `FLAKY_DESELECT` (venv:
  `$PXLOOP_PYTHON`, else `.venv/bin/python`, else `~/pxdev/.venv/bin/python`).
  `FLAKY_DESELECT` holds the timing test `test_speed_five_timeframes_of_1000_bars`, flaky under load; it is deselected
  from the gate only and still runs for humans.
- **Baseline-subset rule.** The first `run` with no `pxloop_baseline.json` (beside `feature_list.json`) runs the suite once
  on the starting tree and records the SET of failing test ids, the deselect list and a timestamp. A feature is accepted
  when its own failing ids are a subset of that baseline; any id outside it is a NEW failure and the feature stays `todo`.
  An empty baseline means the failing set must be empty. Fail closed: at least one pass is needed, and failures the
  summary cannot name (collection errors, a crash, a non-zero exit with nothing listed) are never accepted. Take the
  baseline on a tree you trust; delete the file to re-baseline. `evidence` records `N passed; new failures: none` (or the ids).
  On green the feature is marked `done`, then `git add -A` and a commit titled with the feature title. On red it stays
  `todo` with the failure tail in `evidence` (the next attempt is told about it) and the loop continues. `--dry-run` prints
  the plan and spawns nothing.

## Rails (enforced in code)

- Never `git push`, never merge, never restart or `systemctl` anything; the coding session is also launched with those
  commands denied. Nothing here starts the desk or opens a port.
- Refuses to run on `main`, `master` or a detached HEAD. Commits go on the worktree branch only.
- Before every commit the staged diff is checked. Any of `guard.py`, `limits.py`, `net.py`, `lock.py`, `client.py`,
  `mcp.py` (any directory), `rh/*`, `tests/test_px_guard_pin*`, `TOPSTEP_RULES`, `data/*` or `.env*` aborts the loop (exit 3),
  prints the paths, unstages everything and marks the feature `todo`. Nothing is committed.
- Commits use the git identity already configured (the trader's). The script never sets or overrides one.
- The pure state machine (parse, normalize, choose, mark, gate parse, path refusal) sits at the top of the file and is
  tested offline in `tests/test_pxloop.py`. The spawn and git paths are not unit tested.

A human reviews the branch and merges. If a feature genuinely needs a guard change, the loop will refuse it: do that by hand.

## Example spec

```
Goal: small read-only desk additions.
- A scripts/ report that prints how many bias_log lines fall in each hour CT (read-only, no network).
- A pure helper in projectx_desk/session.py for the overnight range, with tests.
Constraints: offline tests only; no order path; follow AGENTS.md.
```
