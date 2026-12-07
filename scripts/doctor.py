"""Read-only health check for the desk's agent and setup side. One line per check: PASS, FAIL, MISSING or SKIP.

    .venv/bin/python scripts/doctor.py                 # offline checks only
    .venv/bin/python scripts/doctor.py --llm-test      # also asks OpenRouter whether the configured model exists and what it costs

Zero writes (no bytecode either), no ticket, no broker, no desk process needed. Without `--llm-test` it makes NO network request;
with it, exactly one public `GET https://openrouter.ai/api/v1/models` (no key sent). It never prints a secret, a file's contents
or a file's length: tokens are judged by `secretcheck` (via `mcp.weak_token_reason`) and only the reason is printed.

Checks:
  * MCP tool surface: the tools `mcp.build_mcp` registers (in memory) equal the pinned `EXPECTED_TOOLS` in `tests/test_px_mcp.py`
    (plus `arm_trail` when `PX_MCP_TRAIL=1`). The pin is read with `ast`, never imported.
  * Bearer tokens (`PX_MCP_TOKEN`, `PX_OPERATOR_TOKEN`, `PX_CHAT_TOKEN`, `PX_RECORDER_TOKEN`, and the `data/agent_token` file):
    unset is PASS (that feature is off), set and weak is FAIL with the reason.
  * File modes: `.env.projectx`, `data/llm_config.json`, `data/agent_token` must have no group or other bits (0600).
    An absent file is MISSING (not a failure: each is optional); a present one with a looser mode is FAIL.
  * Disk headroom on the checkout's filesystem (`--min-free-gb`, default 1).
  * `--llm-test`: the configured OpenRouter model slug is listed, and its price passes `llm_providers.price_ok` (fails closed).

Exit 0 when nothing FAILed, 1 otherwise. Environment: `.env.projectx` first, shell variables win (as `python -m projectx_desk`).
"""
import sys

sys.dont_write_bytecode = True

import argparse  # noqa: E402
import ast  # noqa: E402
import asyncio  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import stat  # noqa: E402
from pathlib import Path  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PASS, FAIL, MISSING, SKIP = "PASS", "FAIL", "MISSING", "SKIP"
TOKEN_VARS = ("PX_MCP_TOKEN", "PX_OPERATOR_TOKEN", "PX_CHAT_TOKEN", "PX_RECORDER_TOKEN")
MODELS_URL = "https://openrouter.ai/api/v1/models"
MODELS_MAX = 8 * 1024 * 1024


class FetchError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


# ---- environment ----

def read_env_file(path):
    """KEY=VALUE pairs from a dotenv file (comments, blank lines, `export ` and matching quotes handled). Never printed."""
    out = {}
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        if k:
            out[k] = v
    return out


def merged_env(root, environ=None):
    env = read_env_file(Path(root) / ".env.projectx")
    env.update(os.environ if environ is None else environ)
    return env


# ---- checks: each returns a list of (status, name, detail) ----

def expected_tools(root, env):
    """The pinned EXPECTED_TOOLS set, read from tests/test_px_mcp.py with ast. None when it cannot be read."""
    try:
        tree = ast.parse(Path(root, "tests", "test_px_mcp.py").read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "EXPECTED_TOOLS" for t in node.targets):
            try:
                got = set(ast.literal_eval(node.value))
            except ValueError:
                return None
            if env.get("PX_MCP_TRAIL") == "1":
                got.add("arm_trail")
            return got
    return None


def registered_tools(env):
    """Tool names `build_mcp` registers, listed in memory (no server, no network). PX_MCP_TRAIL is read from `env`."""
    from fastmcp import Client
    from projectx_desk.mcp import build_mcp

    old = os.environ.get("PX_MCP_TRAIL")
    try:
        if env.get("PX_MCP_TRAIL") is None:
            os.environ.pop("PX_MCP_TRAIL", None)
        else:
            os.environ["PX_MCP_TRAIL"] = env["PX_MCP_TRAIL"]
        mcp = build_mcp(lambda: None)
    finally:
        if old is None:
            os.environ.pop("PX_MCP_TRAIL", None)
        else:
            os.environ["PX_MCP_TRAIL"] = old

    async def names():
        async with Client(mcp) as c:
            return {t.name for t in await c.list_tools()}
    return asyncio.run(names())


def check_mcp_tools(root, env, lister=registered_tools):
    want = expected_tools(root, env)
    if want is None:
        return [(FAIL, "mcp_tools", "cannot read the EXPECTED_TOOLS pin in tests/test_px_mcp.py")]
    try:
        got = lister(env)
    except Exception as e:      # a broken import is a finding, not a crash
        return [(FAIL, "mcp_tools", f"could not list tools ({type(e).__name__})")]
    if got == want:
        return [(PASS, "mcp_tools", f"{len(got)} tools, matches the pin")]
    extra, gone = sorted(got - want), sorted(want - got)
    return [(FAIL, "mcp_tools", f"{len(got)} registered vs {len(want)} pinned; extra={extra} missing={gone}")]


def _token_line(name, value, weak):
    if value is None or str(value).strip() == "":
        return (PASS, f"token {name}", "unset (feature off)")
    why = weak(value)
    return (FAIL, f"token {name}", f"weak: {why}") if why else (PASS, f"token {name}", "strong")


def agent_token_path(root, env):
    raw = (env.get("PX_CHAT_TOKEN_FILE") or "").strip()
    return Path(raw) if raw else Path(root) / "data" / "agent_token"


def check_tokens(root, env):
    from projectx_desk.mcp import weak_token_reason
    out = [_token_line(v, env.get(v), weak_token_reason) for v in TOKEN_VARS]
    p = agent_token_path(root, env)
    try:
        val = p.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        out.append((MISSING, "token data/agent_token", "no file (desk agent relay off)"))
        return out
    except (OSError, UnicodeDecodeError):
        out.append((FAIL, "token data/agent_token", "unreadable"))
        return out
    out.append(_token_line("data/agent_token", val, weak_token_reason))
    return out


def mode_line(label, path):
    p = Path(path)
    try:
        st = os.stat(p)
    except FileNotFoundError:
        return (MISSING, f"mode {label}", "no such file")
    except OSError as e:
        return (FAIL, f"mode {label}", f"cannot stat ({e.errno})")
    if not stat.S_ISREG(st.st_mode):
        return (FAIL, f"mode {label}", "not a regular file")
    m = stat.S_IMODE(st.st_mode)
    if m & 0o077:
        return (FAIL, f"mode {label}", f"WRONG MODE {m:04o}, want 0600 (chmod 600)")
    return (PASS, f"mode {label}", f"{m:04o}")


def check_modes(root, env):
    from projectx_desk import llm_config
    return [mode_line(".env.projectx", Path(root) / ".env.projectx"),
            mode_line("data/llm_config.json", llm_config.config_path(env) if env.get("PX_LLM_CONFIG") else Path(root) / "data" / "llm_config.json"),
            mode_line("data/agent_token", agent_token_path(root, env))]


def check_disk(root, min_free_gb=1.0, usage=shutil.disk_usage):
    try:
        u = usage(str(root))
    except OSError as e:
        return [(FAIL, "disk", f"cannot read usage ({e.errno})")]
    free_gb, pct = u.free / 1024 ** 3, (100.0 * u.free / u.total) if u.total else 0.0
    st = PASS if free_gb >= min_free_gb else FAIL
    return [(st, "disk", f"{free_gb:.1f} GiB free ({pct:.0f}%), need {min_free_gb:g} GiB")]


# ---- --llm-test (the only network path) ----

def fetch_models(transport=None, timeout=10.0):
    """One public GET of OpenRouter's model list. No key is sent, no redirect followed, 8 MB cap. Raises FetchError(code)."""
    import json

    import httpx
    try:
        with httpx.Client(transport=transport, follow_redirects=False, timeout=timeout, trust_env=False) as c:
            r = c.get(MODELS_URL, headers={"Accept": "application/json"})
            if r.status_code != 200:
                raise FetchError(f"http_{r.status_code}")
            if len(r.content) > MODELS_MAX:
                raise FetchError("too_big")
            return json.loads(r.content)
    except httpx.TimeoutException:
        raise FetchError("timeout") from None
    except httpx.HTTPError:
        raise FetchError("unreachable") from None
    except ValueError:
        raise FetchError("bad_json") from None


def check_llm(root, env, fetcher=fetch_models):
    from projectx_desk import llm_config
    from projectx_desk import llm_providers as lp
    try:
        st = llm_config.load(llm_config.config_path(env), env)
    except Exception as e:
        return [(FAIL, "llm_model", f"config unreadable ({type(e).__name__})")]
    if st is None or st.provider != "openrouter":
        return [(SKIP, "llm_model", "the configured provider is not OpenRouter")]
    slug = st.model or lp.preset("openrouter").default_model
    try:
        prices = lp.openrouter_prices(fetcher())
    except FetchError as e:
        return [(FAIL, "llm_model", f"model list fetch failed: {e.code}")]
    if slug not in prices:
        return [(FAIL, "llm_model", f"{slug} is not listed by OpenRouter"),
                (FAIL, "llm_price", "unknown price (model not listed)")]
    out = [(PASS, "llm_model", f"{slug} resolves")]
    price = prices[slug]
    shown = "unknown" if price is None else f"${price.normalize():f} per M tokens"
    ok = lp.price_ok(slug, price, environ=env)
    out.append((PASS if ok else FAIL, "llm_price", f"{shown}, ceiling ${lp.PRICE_CEILING_USD_PER_M} per M"
                + (" (override off)" if ok and str(env.get(lp.PRICE_OVERRIDE_ENV, "")).strip().lower() == "off" else "")))
    return out


# ---- main ----

def run(root=ROOT, environ=None, llm_test=False, min_free_gb=1.0, lister=registered_tools, fetcher=fetch_models,
        usage=shutil.disk_usage):
    env = merged_env(root, environ)
    lines = []
    lines += check_mcp_tools(root, env, lister)
    lines += check_tokens(root, env)
    lines += check_modes(root, env)
    lines += check_disk(root, min_free_gb, usage)
    lines += check_llm(root, env, fetcher) if llm_test else [(SKIP, "llm_model", "pass --llm-test to check (network)")]
    return lines


def main(argv=None, out=None):
    ap = argparse.ArgumentParser(description="Read-only desk health check (agent and setup side).")
    ap.add_argument("--llm-test", action="store_true", help="also check the configured OpenRouter model and its price (one GET)")
    ap.add_argument("--min-free-gb", type=float, default=1.0)
    a = ap.parse_args(argv)
    out = out or sys.stdout
    lines = run(llm_test=a.llm_test, min_free_gb=a.min_free_gb)
    for st, name, detail in lines:
        print(f"{st:<7} {name}: {detail}", file=out)
    failed = sum(1 for s, *_ in lines if s == FAIL)
    print(f"{'FAIL' if failed else 'OK'}: {failed} failed of {len(lines)} checks", file=out)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
