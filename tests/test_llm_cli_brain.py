"""The CLI-as-brain runner (llm_cli_brain.py + llm_providers.run_cli) against FAKE binaries: shell scripts written into tmp_path.
No real `claude` or `hermes` is ever started here, and nothing leaves the machine."""
import asyncio
import json
import logging
import os
import stat
import time

import pytest

from projectx_desk import chat, llm_cli_brain as brain, llm_config as lc, llm_providers as lp

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the fake binaries are shell scripts")

SYSTEM = "RULES\n\nDESK DIGEST\nPOS: NONE secret-digest-line"
Q = "what is my position? $(touch INJECTED) ; touch INJECTED2 `touch INJECTED3`"
TURNS = [{"role": "user", "content": Q}]
OK_JSON = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "You are flat per the digest.",
                      "usage": {"input_tokens": 120, "output_tokens": 9}})
EXP = lp.Gate(experimental=True)


def fake(tmp_path, name, body):
    """An executable shell script called `name` in its own bin dir. It records its argv, stdin, env, cwd and pid under `seen/`."""
    bind, seen = tmp_path / "bin", tmp_path / "seen"
    bind.mkdir(exist_ok=True)
    seen.mkdir(exist_ok=True)
    f = bind / name
    f.write_text("#!/bin/sh\n"
                 f'printf "%s\\n" "$@" > "{seen}/argv"\n'
                 f'echo $$ > "{seen}/pid"\n'
                 f'pwd > "{seen}/cwd"\n'
                 f'ls -A | wc -l > "{seen}/cwd_entries"\n'
                 f'env > "{seen}/env"\n'
                 f'cat > "{seen}/stdin"\n'
                 + body + "\n", encoding="utf-8")
    f.chmod(f.stat().st_mode | stat.S_IXUSR)
    return {"PATH": str(bind) + os.pathsep + "/usr/bin" + os.pathsep + "/bin", "HOME": str(tmp_path), "PX_MCP_TOKEN": "desk-secret-token", "OPENROUTER_API_KEY": "sk-or-x",
            "ANTHROPIC_API_KEY": "sk-ant-x", "XDG_CONFIG_HOME": str(tmp_path / "xdg")}, seen


def run(provider, env, **kw):
    return brain.run_sync(provider, SYSTEM, TURNS, environ=env, **kw)


def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


# ---- ok ------------------------------------------------------------------------------------------------------------------------

def test_ok_claude_reply_is_typed_and_the_prompt_is_only_on_stdin(tmp_path, caplog):
    env, seen = fake(tmp_path, "claude", f"cat <<'EOF'\n{OK_JSON}\nEOF")
    with caplog.at_level(logging.INFO, logger="px.llm_cli_brain"):
        r = run("claude_cli", env)
    assert (r.ok, r.text, r.error_kind) == (True, "You are flat per the digest.", "")
    assert r.usage() == {"input_tokens": 120, "output_tokens": 9}
    stdin, argv = (seen / "stdin").read_text(), (seen / "argv").read_text()
    assert Q in stdin and "secret-digest-line" in stdin and stdin.startswith("RULES")
    assert "position" not in argv and "secret-digest-line" not in argv and "touch" not in argv      # nothing typed is on the command line
    assert argv.splitlines()[:3] == ["-p", "--output-format", "json"]
    for flag in ("--tools", "--strict-mcp-config", "--disable-slash-commands", "--max-budget-usd"):
        assert flag in argv.splitlines()
    assert "--mcp-config" not in argv and "--allowedTools" not in argv
    # the exact argv is logged, and it holds no prompt content
    line = next(rec.getMessage() for rec in caplog.records if "llm cli brain run" in rec.getMessage())
    logged = json.loads(line.split(": ", 1)[1])
    assert logged == [str(tmp_path / "bin" / "claude"), *brain.RECIPES["claude_cli"].args]
    assert "position" not in caplog.text and "secret-digest-line" not in caplog.text and "flat per the digest" not in caplog.text


def test_the_child_gets_an_allowlisted_env_and_an_empty_private_cwd(tmp_path):
    env, seen = fake(tmp_path, "claude", f"cat <<'EOF'\n{OK_JSON}\nEOF")
    assert run("claude_cli", env).ok
    child = (seen / "env").read_text()
    assert "desk-secret-token" not in child and "PX_MCP_TOKEN" not in child and "sk-or-x" not in child and "sk-ant-x" not in child
    assert f"HOME={tmp_path}" in child and "XDG_CONFIG_HOME=" in child
    cwd = (seen / "cwd").read_text().strip()
    assert "px-brain-" in cwd and not os.path.exists(cwd)                 # a temp dir, removed after the run
    assert (seen / "cwd_entries").read_text().strip() == "0"             # and empty: no file of the checkout, no stdin file


def test_no_shell_ever_reads_the_prompt(tmp_path):
    env, seen = fake(tmp_path, "claude", f"cat <<'EOF'\n{OK_JSON}\nEOF")
    assert run("claude_cli", env).ok
    cwd_parent = os.path.dirname((seen / "cwd").read_text().strip())
    for where in (tmp_path, tmp_path / "bin", seen, os.getcwd(), cwd_parent):
        for name in ("INJECTED", "INJECTED2", "INJECTED3"):
            assert not os.path.exists(os.path.join(str(where), name))
    assert all(isinstance(a, str) for a in brain.RECIPES["claude_cli"].args + brain.RECIPES["hermes_cli"].args)


def test_ok_hermes_plain_text_only_behind_the_gate(tmp_path):
    env, seen = fake(tmp_path, "hermes", 'echo "MES is flat."')
    r = run("hermes_cli", env, gate=EXP)
    assert (r.ok, r.text) == (True, "MES is flat.") and r.usage() == {"input_tokens": None, "output_tokens": None}
    argv = (seen / "argv").read_text().splitlines()
    assert argv == ["chat", "--query-file", "-", "-Q", "--max-turns", "1", "--ignore-rules"]
    assert Q in (seen / "stdin").read_text()


# ---- the gate ------------------------------------------------------------------------------------------------------------------

def test_gate_denies_hermes_cli_and_nothing_runs(tmp_path):
    env, seen = fake(tmp_path, "hermes", 'echo "MES is flat."')
    for gate in (None, lp.Gate(), lp.Gate(experimental=False)):
        r = run("hermes_cli", env, gate=gate)
        assert (r.ok, r.text, r.error_kind) == (False, "", "gate_denied")
    assert not (seen / "pid").exists()                                    # the binary was on the PATH and was never started
    assert brain.build_argv("hermes_cli", env) == (None, "gate_denied")
    assert not brain.available("hermes_cli", env) and brain.available("hermes_cli", env, EXP)


def test_only_the_two_recipe_ids_can_run(tmp_path):
    env, seen = fake(tmp_path, "codex", "echo hi")
    for provider in ("codex", "codex_cli", "openrouter", "", None, 7, "claude_cli; rm -rf /"):
        assert run(provider, env, gate=EXP).error_kind == "gate_denied"
    assert not (seen / "pid").exists()
    assert set(brain.RECIPES) == {"claude_cli", "hermes_cli"}


# ---- failures: each has its own error_kind, never an assumed success -------------------------------------------------------

def test_missing_binary(tmp_path):
    (tmp_path / "empty").mkdir()
    for path in (str(tmp_path / "empty"), "", "relative/bin", str(tmp_path / "nope")):
        r = run("claude_cli", {"PATH": path})
        assert (r.ok, r.error_kind) == (False, "missing_binary")


def test_a_relative_path_entry_or_a_non_executable_file_is_not_a_binary(tmp_path, monkeypatch):
    env, _ = fake(tmp_path, "claude", "echo hi")
    monkeypatch.chdir(tmp_path)
    assert run("claude_cli", {"PATH": "bin"}).error_kind == "missing_binary"
    (tmp_path / "bin" / "claude").chmod(0o600)
    assert run("claude_cli", env).error_kind == "missing_binary"


def test_non_zero_exit(tmp_path):
    env, _ = fake(tmp_path, "claude", "echo 'boom: something broke' >&2\nexit 3")
    r = run("claude_cli", env)
    assert (r.ok, r.text, r.error_kind) == (False, "", "nonzero_exit")
    env, _ = fake(tmp_path, "claude", f"cat <<'EOF'\n{OK_JSON}\nEOF\nexit 1")      # a good-looking reply with a bad exit is still a failure
    assert run("claude_cli", env).error_kind == "nonzero_exit"


def test_timeout_kills_the_child(tmp_path):
    env, seen = fake(tmp_path, "claude", "sleep 30")
    t0 = time.monotonic()
    r = run("claude_cli", env, timeout_s=0.4)
    assert (r.ok, r.error_kind) == (False, "timeout") and time.monotonic() - t0 < 10
    assert not alive(int((seen / "pid").read_text()))


@pytest.mark.parametrize("body", [
    "echo 'this is not json'",
    "printf ''",
    "echo '[1, 2, 3]'",
    "echo '{\"type\": \"assistant\", \"result\": \"hi\"}'",
    "echo '{\"type\": \"result\", \"subtype\": \"success\", \"is_error\": false, \"result\": \"   \"}'",
    "echo '{\"type\": \"result\", \"subtype\": \"success\", \"is_error\": false, \"result\": 5}'",
    "echo '{\"type\": \"result\", \"subtype\": \"success\", \"result\": \"no is_error field\"}'",
    "echo '{\"type\": \"result\", \"subtype\": \"error_max_turns\", \"is_error\": true, \"result\": \"\"}'",
    "echo '{\"type\": \"result\", \"subtype\": \"error_max_budget_usd\", \"is_error\": false, \"result\": \"partial\"}'",
    "printf '\\377\\376 binary'",
])
def test_garbage_output_is_malformed_never_a_reply(tmp_path, body):
    env, _ = fake(tmp_path, "claude", body)
    r = run("claude_cli", env)
    assert (r.ok, r.text, r.error_kind) == (False, "", "malformed_output")


def test_output_past_the_cap_is_malformed(tmp_path):
    env, _ = fake(tmp_path, "hermes", "yes aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa | head -c 400000")

    def small(argv, stdin_text, timeout_s, env, cancel=None):
        return lp.run_cli(argv, stdin_text, timeout_s, env, cancel, max_out=1000)
    assert run("hermes_cli", env, gate=EXP, runner=small).error_kind == "malformed_output"
    assert run("hermes_cli", env, gate=EXP).ok                             # the same output under the real cap is a (cut) reply


@pytest.mark.parametrize("body", [
    "echo '{\"type\": \"result\", \"subtype\": \"success\", \"is_error\": true, \"result\": \"Not logged in · Please run /login\"}'\nexit 1",
    "echo '{\"type\": \"result\", \"subtype\": \"success\", \"is_error\": true, \"result\": \"Invalid API key\"}'",
    "echo 'OAuth token has expired' >&2\nexit 1",
    "echo 'API Error: 401 authentication_error' >&2\nexit 1",
])
def test_auth_failure_is_its_own_kind_and_its_text_never_leaves(tmp_path, body, caplog):
    env, _ = fake(tmp_path, "claude", body)
    with caplog.at_level(logging.DEBUG):
        r = run("claude_cli", env)
    assert (r.ok, r.text, r.error_kind) == (False, "", "auth_failure")
    assert "login" not in caplog.text.lower() and "expired" not in caplog.text.lower() and "401" not in caplog.text


def test_a_good_reply_that_mentions_login_is_not_an_auth_failure(tmp_path):
    ok = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "The digest shows no 401 and nobody is not logged in."})
    env, _ = fake(tmp_path, "claude", f"cat <<'EOF'\n{ok}\nEOF")
    assert run("claude_cli", env).ok


def test_bad_turns_never_start_a_process(tmp_path):
    env, seen = fake(tmp_path, "claude", "echo hi")
    for turns in ([], None, [{"role": "system", "content": "x"}], [{"role": "user", "content": "x" * 5000}],
                  [{"role": "assistant", "content": "x"}]):
        assert brain.run_sync("claude_cli", SYSTEM, turns, environ=env).error_kind == "bad_request"
    assert not (seen / "pid").exists()


def test_a_runner_that_raises_or_returns_nonsense_is_an_error(tmp_path):
    env, _ = fake(tmp_path, "claude", "echo hi")

    def boom(*a):
        raise RuntimeError("x")
    for runner in (boom, lambda *a: None, lambda *a: "ok", lambda *a: lp.CliRun("weird", 0, OK_JSON.encode()),
                   lambda *a: lp.CliRun("ok", None, OK_JSON.encode()), lambda *a: lp.CliRun("ok", True, OK_JSON.encode())):
        r = run("claude_cli", env, runner=runner)
        assert (r.ok, r.error_kind) == (False, "malformed_output")
    assert run("claude_cli", env, runner=lambda *a: lp.CliRun("ok", 0, OK_JSON.encode())).ok


def test_reply_is_redacted_and_capped(tmp_path):
    leak = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "key sk-or-v1-" + "b" * 40 + " " + "z" * 20000})
    env, _ = fake(tmp_path, "claude", f"cat <<'EOF'\n{leak}\nEOF")
    r = run("claude_cli", env)
    assert r.ok and "b" * 40 not in r.text and len(r.text) <= brain.MAX_REPLY


# ---- run_cli itself ----------------------------------------------------------------------------------------------------------------

def test_run_cli_refuses_anything_but_an_absolute_argument_list(tmp_path):
    env = {"PATH": "/usr/bin:/bin"}
    for argv in ("echo hi", ["echo", "hi"], [], None, ["/bin/echo", 5], ["/bin/echo", "a\x00b"]):
        assert lp.run_cli(argv, "", 5, env).status == "spawn_failed"
    for timeout in (0, -1, None, "soon", 10**6):
        assert lp.run_cli(["/bin/echo", "hi"], "", timeout, env).status == "spawn_failed"
    assert lp.run_cli([str(tmp_path / "missing")], "", 5, env).status == "spawn_failed"
    r = lp.run_cli(["/bin/echo", "$(id)", ";", "ls"], "", 5, env)
    assert (r.status, r.returncode, r.stdout) == ("ok", 0, b"$(id) ; ls\n")       # arguments are data: no shell expands them
    assert "stdout" not in repr(r) and "$(id)" not in repr(r)


# ---- async: cancel, single flight --------------------------------------------------------------------------------------------

def test_cancel_kills_the_child_and_frees_the_runner(tmp_path):
    env, seen = fake(tmp_path, "claude", "sleep 30")

    async def go():
        task = asyncio.ensure_future(brain.ask("claude_cli", SYSTEM, TURNS, environ=env))
        for _ in range(200):
            await asyncio.sleep(0.02)
            if (seen / "pid").exists() and (seen / "pid").read_text().strip():
                break
        second = await brain.ask("claude_cli", SYSTEM, TURNS, environ=env)         # one question at a time
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return second
    t0 = time.monotonic()
    second = asyncio.run(go())
    assert second.error_kind == "busy" and time.monotonic() - t0 < 15
    assert not alive(int((seen / "pid").read_text()))
    assert brain._busy is False
    env2, _ = fake(tmp_path, "claude", f"cat <<'EOF'\n{OK_JSON}\nEOF")
    assert asyncio.run(brain.ask("claude_cli", SYSTEM, TURNS, environ=env2)).ok    # usable again after the cancel


# ---- the Ask box uses it for a saved CLI provider (no relay) ----------------------------------------------------------------

def _chat(monkeypatch, tmp_path, provider, runner, experimental=False):
    monkeypatch.setenv("PX_LLM_CONFIG", str(tmp_path / "llm.json"))
    if experimental:
        monkeypatch.setenv("PX_LLM_EXPERIMENTAL", "1")
    env, seen = fake(tmp_path, "claude" if provider == "claude_cli" else "hermes", "echo should-not-run-in-this-test")
    monkeypatch.setenv("PATH", env["PATH"])
    lc.save({"provider": provider})
    return chat.Chat(None, cli_runner=runner), seen


def test_chat_routes_a_saved_cli_provider_to_the_runner_not_the_relay(monkeypatch, tmp_path):
    got = {}

    def runner(argv, stdin_text, timeout_s, env, cancel=None):
        got.update(argv=argv, stdin=stdin_text, env=env)
        return lp.CliRun("ok", 0, OK_JSON.encode())
    c, seen = _chat(monkeypatch, tmp_path, "claude_cli", runner)
    assert lc.route() == "cli_brain" and c.enabled is True                # no PX_CHAT_URL, no agent process
    out = asyncio.run(c.ask_full("am I flat?", None, "POS: NONE"))
    assert out["reply"] == "You are flat per the digest." and out["usage"] == {"input_tokens": 120, "output_tokens": 9}
    assert "am I flat?" in got["stdin"] and "POS: NONE" in got["stdin"] and "am I flat?" not in " ".join(got["argv"])
    assert not any(k.startswith("PX_") for k in got["env"])
    assert not (seen / "pid").exists()


@pytest.mark.parametrize("run_,code,status", [
    (lp.CliRun("spawn_failed"), "cli_missing", 502), (lp.CliRun("timeout"), "timeout", 504),
    (lp.CliRun("ok", 2, b"", b"boom"), "cli_failed", 502), (lp.CliRun("ok", 0, b"garbage"), "bad_reply", 502),
    (lp.CliRun("ok", 1, b"", b"Please run /login"), "unauthorized", 502), (lp.CliRun("cancelled"), "cli_failed", 502)])
def test_chat_maps_each_failure_to_a_fixed_code(monkeypatch, tmp_path, run_, code, status):
    c, _ = _chat(monkeypatch, tmp_path, "claude_cli", lambda *a: run_)
    with pytest.raises(chat.ChatError) as e:
        asyncio.run(c.ask_full("am I flat?", None, "POS: NONE"))
    assert (e.value.code, e.value.status) == (code, status)
    assert set(chat.CLI_ERRORS) == set(brain.ERROR_KINDS)


def test_chat_cli_brain_is_text_only_and_hermes_needs_the_gate(monkeypatch, tmp_path):
    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
    ran = []
    c, _ = _chat(monkeypatch, tmp_path, "hermes_cli", lambda *a: ran.append(1) or lp.CliRun("ok", 0, b"flat"), experimental=True)
    with pytest.raises(chat.ChatError) as e:
        asyncio.run(c.ask_full("look", [{"data": png}], None))
    assert e.value.code == "images need the desk agent" and not ran
    assert asyncio.run(c.ask_full("am I flat?", None, None))["reply"] == "flat" and ran == [1]
    monkeypatch.delenv("PX_LLM_EXPERIMENTAL")                              # the switch goes off: the saved hermes_cli is not a choice any more
    assert lc.route() == "cli" and c.enabled is False
    with pytest.raises(chat.ChatError) as e:
        asyncio.run(c.ask_full("am I flat?", None, None))
    assert e.value.code == "chat off" and ran == [1]
