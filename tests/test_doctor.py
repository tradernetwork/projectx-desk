"""scripts/doctor.py: read-only, offline unless --llm-test, never prints a secret. No real HTTP: the fetcher is always mocked."""
import ast
import importlib.util
import io
import json
import os
from collections import namedtuple
from pathlib import Path

import httpx
import pytest

from tests.test_px_mcp import EXPECTED_TOOLS

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("px_doctor", ROOT / "scripts" / "doctor.py")
doc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(doc)

GOOD = "9f2c61b7a04e83d5c7b1e690a3f48d2e5b7c9a10d6e4f3b2a1c8d7e6f5a49b30"
Usage = namedtuple("Usage", "total used free")
BIG = lambda _p: Usage(100 * 1024 ** 3, 50 * 1024 ** 3, 50 * 1024 ** 3)       # noqa: E731


def mkroot(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_px_mcp.py").write_text((ROOT / "tests" / "test_px_mcp.py").read_text())
    (tmp_path / "data").mkdir()
    return tmp_path


def by_name(lines):
    return {n: (s, d) for s, n, d in lines}


def no_net():
    raise AssertionError("network used without --llm-test")


def test_pin_is_read_without_import_and_matches_the_test_constant(tmp_path):
    root = mkroot(tmp_path)
    assert doc.expected_tools(root, {}) == EXPECTED_TOOLS
    assert doc.expected_tools(root, {"PX_MCP_TRAIL": "1"}) == EXPECTED_TOOLS | {"arm_trail"}
    assert doc.expected_tools(tmp_path / "nowhere", {}) is None


def test_real_tool_surface_matches_the_pin():
    assert doc.check_mcp_tools(ROOT, {})[0][0] == doc.PASS


def test_tool_count_mismatch_fails(tmp_path):
    root = mkroot(tmp_path)
    s, _, d = doc.check_mcp_tools(root, {}, lister=lambda env: EXPECTED_TOOLS | {"place_order"})[0]
    assert s == doc.FAIL and "place_order" in d
    assert doc.check_mcp_tools(root, {}, lister=lambda env: EXPECTED_TOOLS)[0][0] == doc.PASS


def test_tokens_unset_strong_weak_and_never_quoted(tmp_path):
    root = mkroot(tmp_path)
    weak = "changeme" + "0123456789abcdef" * 2
    lines = by_name(doc.check_tokens(root, {"PX_MCP_TOKEN": GOOD, "PX_CHAT_TOKEN": weak}))
    assert lines["token PX_MCP_TOKEN"][0] == doc.PASS
    assert lines["token PX_CHAT_TOKEN"][0] == doc.FAIL and "placeholder" in lines["token PX_CHAT_TOKEN"][1]
    assert lines["token PX_OPERATOR_TOKEN"] == (doc.PASS, "unset (feature off)")
    assert lines["token data/agent_token"][0] == doc.MISSING
    blob = repr(lines)
    assert GOOD not in blob and weak not in blob


def test_agent_token_file_is_judged(tmp_path):
    root = mkroot(tmp_path)
    (root / "data" / "agent_token").write_text("short\n")
    s, d = by_name(doc.check_tokens(root, {}))["token data/agent_token"]
    assert s == doc.FAIL and "short" not in d.replace("shorter", "")
    (root / "data" / "agent_token").write_text(GOOD + "\n")
    assert by_name(doc.check_tokens(root, {}))["token data/agent_token"][0] == doc.PASS


def test_modes_missing_wrong_and_ok(tmp_path):
    root = mkroot(tmp_path)
    secret = "PX_MCP_TOKEN=" + GOOD
    (root / ".env.projectx").write_text(secret + "\n")
    os.chmod(root / ".env.projectx", 0o644)
    (root / "data" / "llm_config.json").write_text("{}")
    os.chmod(root / "data" / "llm_config.json", 0o600)
    lines = by_name(doc.check_modes(root, {}))
    assert lines["mode .env.projectx"][0] == doc.FAIL and "WRONG MODE 0644" in lines["mode .env.projectx"][1]
    assert lines["mode data/llm_config.json"] == (doc.PASS, "0600")
    assert lines["mode data/agent_token"] == (doc.MISSING, "no such file")
    assert secret not in repr(lines) and str(len(secret)) not in "".join(d for _, d in lines.values())


def test_disk_headroom(tmp_path):
    assert doc.check_disk(tmp_path, 1.0, BIG)[0][0] == doc.PASS
    tiny = lambda _p: Usage(100 * 1024 ** 3, 100 * 1024 ** 3 - 1024, 1024)     # noqa: E731
    assert doc.check_disk(tmp_path, 1.0, tiny)[0][0] == doc.FAIL


def test_run_is_offline_by_default_and_writes_nothing(tmp_path):
    root = mkroot(tmp_path)
    (root / ".env.projectx").write_text("PX_MCP_TOKEN=" + GOOD + "\n")
    os.chmod(root / ".env.projectx", 0o600)
    before = sorted((p, p.stat().st_mtime_ns) for p in root.rglob("*"))
    lines = doc.run(root, environ={}, lister=lambda env: EXPECTED_TOOLS, fetcher=no_net, usage=BIG)
    assert by_name(lines)["llm_model"][0] == doc.SKIP
    assert by_name(lines)["token PX_MCP_TOKEN"][0] == doc.PASS        # read from .env.projectx
    assert not [s for s, *_ in lines if s == doc.FAIL]
    assert sorted((p, p.stat().st_mtime_ns) for p in root.rglob("*")) == before


def test_shell_env_wins_over_env_file(tmp_path):
    root = mkroot(tmp_path)
    (root / ".env.projectx").write_text('export PX_CHAT_TOKEN="tiny"\n# comment\n')
    assert doc.merged_env(root, {})["PX_CHAT_TOKEN"] == "tiny"
    assert doc.merged_env(root, {"PX_CHAT_TOKEN": GOOD})["PX_CHAT_TOKEN"] == GOOD


def _llm_cfg(root, model):
    p = root / "data" / "llm_config.json"
    p.write_text(json.dumps({"provider": "openrouter", "base_url": "", "model": model, "lan_http": False, "key": "", "key_seal": ""}))
    os.chmod(p, 0o600)
    return {"PX_LLM_CONFIG": str(p)}


MODELS = {"data": [{"id": "deepseek/deepseek-v4-flash", "pricing": {"prompt": "0.00000009", "completion": "0.00000018"}},
                   {"id": "big/model", "pricing": {"prompt": "0.000003", "completion": "0.000015"}},
                   {"id": "nopr/model"}]}


def test_llm_test_resolves_and_prices(tmp_path):
    root = mkroot(tmp_path)
    lines = by_name(doc.check_llm(root, _llm_cfg(root, ""), fetcher=lambda: MODELS))      # blank model = preset default
    assert lines["llm_model"][0] == doc.PASS and lines["llm_price"][0] == doc.PASS
    lines = by_name(doc.check_llm(root, _llm_cfg(root, "big/model"), fetcher=lambda: MODELS))
    assert lines["llm_model"][0] == doc.PASS and lines["llm_price"][0] == doc.FAIL
    lines = by_name(doc.check_llm(root, _llm_cfg(root, "nopr/model"), fetcher=lambda: MODELS))
    assert lines["llm_price"][0] == doc.FAIL and "unknown" in lines["llm_price"][1]
    lines = by_name(doc.check_llm(root, _llm_cfg(root, "gone/model"), fetcher=lambda: MODELS))
    assert lines["llm_model"][0] == doc.FAIL


def test_llm_test_override_passes(tmp_path):
    root = mkroot(tmp_path)
    env = {**_llm_cfg(root, "big/model"), "PX_LLM_PRICE_CEILING_OVERRIDE": "off"}
    s, d = by_name(doc.check_llm(root, env, fetcher=lambda: MODELS))["llm_price"]
    assert s == doc.PASS and "override" in d


def test_llm_test_fetch_failure_and_non_openrouter(tmp_path):
    root = mkroot(tmp_path)

    def boom():
        raise doc.FetchError("timeout")
    assert by_name(doc.check_llm(root, _llm_cfg(root, ""), fetcher=boom))["llm_model"] == (doc.FAIL, "model list fetch failed: timeout")
    assert doc.check_llm(root, {"PX_LLM_CONFIG": str(root / "data" / "none.json")}, fetcher=no_net)[0][0] == doc.SKIP


def test_fetch_models_uses_one_keyless_get_over_a_mock_transport():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json=MODELS)
    assert doc.fetch_models(httpx.MockTransport(handler)) == MODELS
    assert len(seen) == 1 and seen[0].method == "GET" and str(seen[0].url) == doc.MODELS_URL
    assert "authorization" not in {k.lower() for k in seen[0].headers}
    for resp, code in ((httpx.Response(500), "http_500"), (httpx.Response(200, content=b"not json"), "bad_json")):
        with pytest.raises(doc.FetchError) as e:
            doc.fetch_models(httpx.MockTransport(lambda req, r=resp: r))
        assert e.value.code == code


def test_main_exit_codes(tmp_path, monkeypatch):
    monkeypatch.setattr(doc, "run", lambda **kw: [(doc.PASS, "a", "x"), (doc.MISSING, "b", "y")])
    buf = io.StringIO()
    assert doc.main([], buf) == 0 and "OK: 0 failed" in buf.getvalue()
    monkeypatch.setattr(doc, "run", lambda **kw: [(doc.PASS, "a", "x"), (doc.FAIL, "b", "y")])
    buf = io.StringIO()
    assert doc.main([], buf) == 1 and "FAIL    b: y" in buf.getvalue()


def test_doctor_has_no_write_shapes_and_no_order_path():
    tree = ast.parse((ROOT / "scripts" / "doctor.py").read_text())
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not attrs & {"write", "write_text", "write_bytes", "post", "put", "patch", "delete", "unlink", "mkdir", "chmod",
                        "replace", "rename", "place", "preview", "flatten"}
    mods = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    mods |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not [m for m in mods if m.split(".")[-1] in ("guard", "client", "hub", "app")]
