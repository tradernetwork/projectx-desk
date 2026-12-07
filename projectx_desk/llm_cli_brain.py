"""A signed-in AI CLI as the Ask box brain: ONE runner for `claude_cli` and `hermes_cli`.

Text in, text out. The CLI gets the fixed desk rules, the `/ai/digest` text the caller passes in and the typed question on STDIN
and returns text. It gets no desk state, no MCP server, no file of this checkout (its cwd is an empty temp directory) and no
variable of the desk's environment (an allowlist: no `PX_*`, no provider key).

Rules:

* The binary is found by a PATH walk (`llm_providers.find_in_path`: absolute entries, exact name, executable regular file). Never a
  shell, never `$SHELL -lc`, never a hardcoded path. The command is an argument LIST built only from the constants in `RECIPES`.
* Nothing the trader typed and nothing from the digest is ever on the command line (other local processes can read a command line).
  That is also why the argv can be logged exactly as run: it holds a path and flags, never prompt content.
* One process, a hard timeout (`TIMEOUT_S`), an output cap, one question at a time, cancellable (the child is killed).
* Bounded to one model turn: Claude runs with every built-in tool off (`--tools ""`), no MCP server (`--strict-mcp-config`), no
  slash commands and a spend cap for the one question (`--max-budget-usd`), so there is nothing to take a second turn with. Hermes
  runs with `--max-turns 1`.
* `hermes_cli` runs only when the experimental gate allows it (`PX_LLM_EXPERIMENTAL=1`), checked HERE again at run time.
  It is NOT provably tool-less: Hermes has no verified switch that turns its own tools off (see `docs/AI_AGENTS.md`).
* The result is typed: `Result(ok, text, error_kind)`. `error_kind` is a fixed word from `ERROR_KINDS`; the CLI's own output is
  never returned on a failure and never logged. Anything not positively recognised as a good reply is an error (fails closed).

The process itself is started by `llm_providers.run_cli`, the one module the guard pin lets import `subprocess`. This module
imports no guard, client, hub, mcp or app, and `tests/test_brain_no_order_path.py` pins that.
"""
import asyncio
import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field

from . import llm_chat, redact
from . import llm_providers as lp

log = logging.getLogger("px.llm_cli_brain")

TIMEOUT_S = 120.0                 # under chat.py's 300 s relay timeout
MAX_REPLY = llm_chat.MAX_REPLY
MAX_STDIN = 80_000                # characters: the rules, the capped digest and the capped turns fit well inside
CLAUDE_BUDGET_USD = "0.50"        # --max-budget-usd for one question

ERROR_KINDS = ("missing_binary", "timeout", "nonzero_exit", "malformed_output", "auth_failure",
               "gate_denied", "cancelled", "busy", "bad_request")

# The system prompt on the command line is this CONSTANT. The rules are repeated on stdin with the digest.
SYSTEM = ("You are a text-only assistant. You have no tools. Follow the rules at the top of the input, "
          "answer the question at the end of it, and reply with plain text only.")

# Environment the child may see. Nothing of the desk's (`PX_*`) and no provider key: the CLI uses its own signed-in login.
ENV_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TZ",
            "HERMES_HOME", "CLAUDE_CONFIG_DIR",
            "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT", "TEMP", "TMP", "HOMEDRIVE", "HOMEPATH")
ENV_KEEP_PREFIX = ("XDG_",)

# Signs of "you are not signed in", matched ONLY on a failed run (stderr, or the error text of a JSON result). Fixed patterns;
# the text they matched is never returned or logged.
AUTH_RE = re.compile(
    r"not logged in|please run /login|run `?(claude|hermes) (login|auth|setup)|invalid api key|invalid x-api-key|"
    r"authentication[_ ]error|authentication failed|unauthorized|oauth token (has )?expired|token (has )?expired|"
    r"no (api key|credentials|provider) (found|configured)|\b401\b", re.I)


@dataclass(frozen=True)
class Result:
    """`ok` True: `text` is the reply (redacted, capped), `error_kind` is "". `ok` False: `text` is "", `error_kind` is a fixed word."""
    ok: bool
    text: str = field(default="", repr=False)
    error_kind: str = ""
    input_tokens: object = None
    output_tokens: object = None

    def usage(self):
        return {"input_tokens": self.input_tokens, "output_tokens": self.output_tokens}


def _fail(kind):
    return Result(False, "", kind if kind in ERROR_KINDS else "malformed_output")


# ---- output parsers: (stdout bytes) -> (text, input_tokens, output_tokens, error_text). text None = not a usable reply --------

def _parse_claude(raw):
    """`claude -p --output-format json`: one JSON object, type "result". A reply only when it says success and is not an error."""
    try:
        d = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, None, None, ""
    if not isinstance(d, dict) or d.get("type") != "result":
        return None, None, None, ""
    r = d.get("result")
    r = r if isinstance(r, str) else ""
    if d.get("is_error") is not False or d.get("subtype") != "success":
        return None, None, None, r
    u = d.get("usage") if isinstance(d.get("usage"), dict) else {}
    return r, llm_chat._count(u.get("input_tokens")), llm_chat._count(u.get("output_tokens")), ""


def _parse_text(raw):
    """A CLI that prints the final answer as plain text (Hermes `-Q`). Must be valid UTF-8 with no NUL; no token counts exist."""
    try:
        t = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, None, None, ""
    if "\x00" in t:
        return None, None, None, ""
    return t, None, None, ""


@dataclass(frozen=True)
class Recipe:
    provider: str             # the provider id in llm_providers.PRESETS
    cli_id: str               # the roster entry in llm_providers.REGISTRY (its `binaries` are what the PATH walk looks for)
    args: tuple               # CONSTANT flags after the binary. Never formatted, never extended with caller text
    parse: object


RECIPES = {
    "claude_cli": Recipe("claude_cli", "claude", (
        "-p", "--output-format", "json", "--system-prompt", SYSTEM, "--tools", "", "--strict-mcp-config",
        "--disable-slash-commands", "--no-session-persistence", "--max-budget-usd", CLAUDE_BUDGET_USD), _parse_claude),
    "hermes_cli": Recipe("hermes_cli", "hermes", (
        "chat", "--query-file", "-", "-Q", "--max-turns", "1", "--ignore-rules"), _parse_text),
}


def child_env(environ=None):
    """The allowlisted environment for the child. Values are copied as they are; nothing is added."""
    env = os.environ if environ is None else environ
    return {k: v for k, v in env.items()
            if isinstance(k, str) and isinstance(v, str) and (k in ENV_KEEP or k.startswith(ENV_KEEP_PREFIX))}


def build_argv(provider, environ=None, gate=None):
    """(argv, "") or (None, error_kind). The gate is asked first; the binary comes from a PATH walk; the rest is the recipe's constants."""
    r = RECIPES.get(provider) if isinstance(provider, str) else None
    if r is None or not (gate or lp.Gate()).allows(r.provider):
        return None, "gate_denied"
    entry = lp.cli_entry(r.cli_id)
    env = os.environ if environ is None else environ
    pv = env.get("PATH", "") or ""
    binp = next((p for p in (lp.find_in_path(pv, b) for b in (entry.binaries if entry else ())) if p), None)
    if binp is None:
        return None, "missing_binary"
    return [binp, *r.args], ""


def available(provider, environ=None, gate=None):
    """True when the provider may run and its binary is on the PATH. Runs nothing."""
    return build_argv(provider, environ, gate)[0] is not None


def build_stdin(system, turns):
    """The whole input as one text: the rules and digest (`llm_chat.build_system`), then the conversation, the question last.
    Raises llm_chat.LlmError("bad_request") on turns `llm_chat` would refuse."""
    clean = llm_chat._turns(turns)
    lines = [system if isinstance(system, str) else "", "", "CONVERSATION (the last USER line is the question to answer)"]
    lines += [("USER: " if t["role"] == "user" else "ASSISTANT: ") + t["content"] for t in clean]
    text = "\n".join(lines) + "\n"
    if len(text) > MAX_STDIN:
        raise llm_chat.LlmError("bad_request")
    return text


def classify(recipe, run):
    """A `llm_providers.CliRun` to a Result. The order matters: process state first, then sign-in, then exit code, then the output."""
    if not isinstance(run, lp.CliRun) or run.status not in lp.CLI_STATUSES:
        return _fail("malformed_output")
    if run.status == "spawn_failed":
        return _fail("missing_binary")
    if run.status in ("timeout", "cancelled"):
        return _fail(run.status)
    if run.status == "too_big":
        return _fail("malformed_output")
    rc = run.returncode
    if not isinstance(rc, int) or isinstance(rc, bool):
        return _fail("malformed_output")
    text, tin, tout, err_text = recipe.parse(run.stdout)
    failed = rc != 0 or text is None
    if failed:
        seen = run.stderr.decode("utf-8", "replace") + "\n" + (err_text or "")
        if rc != 0 and not err_text:
            seen += "\n" + run.stdout[:lp.CLI_MAX_ERR].decode("utf-8", "replace")
        if AUTH_RE.search(seen):
            return _fail("auth_failure")
        return _fail("nonzero_exit" if rc != 0 else "malformed_output")
    text = redact.redact_secrets(text.strip())[:MAX_REPLY]
    if not text:
        return _fail("malformed_output")
    return Result(True, text, "", tin, tout)


def run_sync(provider, system, turns, *, environ=None, gate=None, timeout_s=TIMEOUT_S, cancel=None, runner=lp.run_cli):
    """One question, blocking. Returns a Result and never raises. `runner` is for tests."""
    argv, kind = build_argv(provider, environ, gate)
    if argv is None:
        return _fail(kind)
    try:
        stdin_text = build_stdin(system, turns)
    except llm_chat.LlmError:
        return _fail("bad_request")
    log.info("llm cli brain run: %s", json.dumps(argv))          # a path and constant flags: no prompt, no digest, no key
    try:
        run = runner(argv, stdin_text, timeout_s, child_env(environ), cancel)
    except Exception:  # noqa: BLE001  (an unknown state is an error return, never a guess)
        return _fail("malformed_output")
    res = classify(RECIPES[provider], run)
    log.info("llm cli brain done: provider=%s ok=%s error_kind=%s", provider, res.ok, res.error_kind or "-")
    return res


_busy = False


async def ask(provider, system, turns, *, environ=None, gate=None, timeout_s=TIMEOUT_S, runner=lp.run_cli):
    """One question from async code. The CLI runs in a worker thread; one at a time (a second call is `busy`). Cancelling the
    awaiting task kills the child process before the cancellation is re-raised. Returns a Result."""
    global _busy
    if _busy:
        return _fail("busy")
    _busy = True
    stop = threading.Event()
    fut = asyncio.ensure_future(asyncio.to_thread(
        run_sync, provider, system, turns, environ=environ, gate=gate, timeout_s=timeout_s, cancel=stop, runner=runner))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        stop.set()
        try:
            await asyncio.wait_for(asyncio.shield(fut), lp.CLI_KILL_WAIT_S + 5.0)
        except BaseException:  # noqa: BLE001  (the cancellation below is what the caller sees)
            pass
        raise
    finally:
        _busy = False
