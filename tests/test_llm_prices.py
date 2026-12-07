"""The cost ceiling where a model is chosen and used: the pure rule, the offline price cache, the refusal in `llm_config.save`
and `resolve`, the override, and the refresh. Offline: every fetch here is a fake or an httpx.MockTransport."""
import ast
import json
import logging
import pathlib
import threading
from decimal import Decimal

import httpx
import pytest

from projectx_desk import llm_config as lc, llm_prices as lpr, llm_providers as lp
from test_px_llm_routes import make, post

ROOT = pathlib.Path(__file__).resolve().parent.parent
KEY = "sk-or-v1-" + "a" * 40
OVR = {lp.PRICE_OVERRIDE_ENV: "off"}
MODELS = {"data": [
    {"id": "cheap/model", "pricing": {"prompt": "0.00000005", "completion": "0.0000002"}},          # $0.20 per M
    {"id": "edge/model", "pricing": {"prompt": "0.0000001", "completion": "0.0000015"}},            # $1.50 per M: exactly the ceiling
    {"id": "dear/model", "pricing": {"prompt": "0.000003", "completion": "0.000015"}},              # $15 per M
    {"id": "odd/model", "pricing": {"prompt": "free", "completion": "0.0000001"}},                  # unreadable: unknown
    {"id": "bare/model"},
]}


@pytest.fixture
def cache(tmp_path):
    p = tmp_path / "prices" / "llm_prices.json"
    assert lpr.refresh(p, fetcher=lambda: MODELS, now=lambda: 1000.0) == 3
    return p


@pytest.fixture
def env(cache):
    return {"PX_LLM_PRICES": str(cache)}


@pytest.fixture
def cfg(tmp_path):
    return tmp_path / "cfg" / "llm_config.json"


# ---- the pure rule: (slug, price, ceiling) -> "" | price_unknown | price_over ---------------------------------------------

@pytest.mark.parametrize("price,want", [
    (Decimal("1.50"), ""), ("1.5", ""), (1.5, ""), (0, ""), ("0.18", ""),
    (Decimal("1.5000001"), "price_over"), ("1.51", "price_over"), (15, "price_over"),
    (None, "price_unknown"), ("", "price_unknown"), ("abc", "price_unknown"), (float("nan"), "price_unknown"),
    (float("inf"), "price_unknown"), (-1, "price_unknown"), (True, "price_unknown"), ([1], "price_unknown")])
def test_decide_boundary_and_unknown(price, want):
    assert lpr.decide("a/b", price, environ={}) == want


def test_decide_takes_the_ceiling_and_refuses_a_bad_slug_or_ceiling():
    assert lpr.decide("a/b", "2", Decimal("2"), {}) == "" and lpr.decide("a/b", "2.01", Decimal("2"), {}) == "price_over"
    assert lpr.decide("a/b", "1", None, {}) != "" and lpr.decide("a/b", "1", "junk", {}) != ""
    assert lpr.decide("bad slug!", "0.1", environ={}) != "" and lpr.decide(None, "0.1", environ={}) != ""
    assert set(lpr.CODES) == {"price_unknown", "price_over"}


def test_override_allows_and_is_logged(caplog):
    with caplog.at_level(logging.WARNING, logger="px.llm_providers"):
        assert lpr.decide("dear/model", "15", environ=OVR) == ""
        assert lpr.decide("dear/model", None, environ=OVR) == ""
    assert caplog.text.count("BYPASSED") == 2 and lp.PRICE_OVERRIDE_ENV in caplog.text and "dear/model" in caplog.text
    for v in ("", "0", "on", "yes", "offf"):                               # only the exact word turns the ceiling off
        assert lpr.decide("dear/model", "15", environ={lp.PRICE_OVERRIDE_ENV: v}) == "price_over"


def test_messages_name_the_override_variable():
    for code in lpr.CODES:
        assert "PX_LLM_PRICE_CEILING_OVERRIDE" in lpr.message(code) and "$1.50" in lpr.message(code)
    js = (ROOT / "projectx_desk" / "static" / "llmsetup.js").read_text(encoding="utf-8")
    for code in lpr.CODES:
        line = next(ln for ln in js.splitlines() if ln.strip().startswith(code + ":"))
        assert "PX_LLM_PRICE_CEILING_OVERRIDE=off" in line


# ---- the cache: offline, and a miss is unknown ----------------------------------------------------------------------------

def test_lookup_reads_the_cache_and_a_miss_is_none(cache):
    assert lpr.lookup("openrouter", "cheap/model", cache) == Decimal("0.2")
    assert lpr.lookup("openrouter", "edge/model", cache) == Decimal("1.5")
    assert lpr.lookup("openrouter", "odd/model", cache) is None and lpr.lookup("openrouter", "bare/model", cache) is None
    assert lpr.lookup("openrouter", "not/listed", cache) is None and lpr.lookup("openai", "cheap/model", cache) is None
    d = json.loads(cache.read_text())
    assert d["fetched"] == 1000.0 and set(d["prices"]["openrouter"]) == {"cheap/model", "edge/model", "dear/model"}


@pytest.mark.parametrize("body", [None, "", "not json", "[]", '{"prices": []}', '{"prices": {"openrouter": []}}',
                                  '{"prices": {"openrouter": {"cheap/model": "free"}}}', '{"prices": {"openrouter": {"cheap/model": -1}}}',
                                  '{"prices": {"nobody": {"cheap/model": "0.1"}}}', '{"prices": {"openrouter": {"bad slug": "0.1"}}}'])
def test_cache_miss_paths_all_fail_closed(tmp_path, body):
    p = tmp_path / "llm_prices.json"
    if body is not None:
        p.write_text(body)
    assert lpr.lookup("openrouter", "cheap/model", p) is None
    assert lpr.check(lp.preset("openrouter"), "cheap/model", p, {}) == "price_unknown"
    assert lpr.check(lp.preset("openrouter"), "cheap/model", p, OVR) == ""


def test_an_oversized_cache_is_no_cache(tmp_path):
    p = tmp_path / "llm_prices.json"
    p.write_text(json.dumps({"prices": {"openrouter": {"cheap/model": "0.1"}}, "pad": "x" * (lpr.MAX_FILE + 1)}))
    assert lpr.lookup("openrouter", "cheap/model", p) is None


def test_only_hosted_presets_are_priced(cache):
    assert [p.id for p in lp.PRESETS if lpr.priced(p)] == ["openrouter", "openai", "venice", "anthropic"]
    for pid in ("ollama", "lmstudio", "custom", "hermes", "claude_cli", "hermes_cli"):
        assert lpr.check(lp.preset(pid), "anything", cache, {}) == ""
    assert lpr.check(lp.preset("openrouter"), "", cache, {}) == "price_unknown"          # blank = the preset default, which this cache lacks
    assert lpr.check(lp.preset("openai"), "gpt-4.1-mini", cache, {}) == "price_unknown"  # no list for it: unknown, never guessed
    assert lpr.check(None, "x", cache, {}) == ""


# ---- the selection path: llm_config.save / resolve / view ------------------------------------------------------------------

def test_save_refuses_a_model_over_the_ceiling_or_without_a_price(cfg, env):
    v = lc.save({"provider": "openrouter", "key": KEY, "model": "cheap/model"}, cfg, env)
    assert v["model"] == "cheap/model" and v["price_blocked"] == ""
    assert lc.save({"model": "edge/model"}, cfg, env)["model"] == "edge/model"            # exactly at the ceiling is allowed
    for model, code in (("dear/model", "price_over"), ("odd/model", "price_unknown"), ("not/listed", "price_unknown"),
                        ("", "price_unknown")):
        with pytest.raises(lc.ConfigError) as e:
            lc.save({"provider": "openrouter", "model": model}, cfg, env)
        assert e.value.code == code and "PX_LLM_PRICE_CEILING_OVERRIDE" in e.value.message and KEY not in e.value.message
    assert lc.load(cfg, env).model == "edge/model"                                        # a refused save changed nothing
    assert lc.resolve(cfg, env).model == "edge/model"


def test_save_with_no_cache_at_all_fails_closed(cfg, tmp_path):
    none = {"PX_LLM_PRICES": str(tmp_path / "absent.json")}
    with pytest.raises(lc.ConfigError) as e:
        lc.save({"provider": "openrouter", "key": KEY}, cfg, none)
    assert e.value.code == "price_unknown" and not cfg.exists()
    with pytest.raises(lc.ConfigError):
        lc.save({"provider": "anthropic", "key": "sk-ant-" + "a" * 40}, cfg, none)
    lc.save({"provider": "ollama"}, cfg, none)                                            # local: not priced
    lc.save({"provider": "claude_cli"}, cfg, none)                                        # a CLI: not priced


def test_override_lets_a_dear_or_unknown_model_be_saved_and_used_and_is_logged(cfg, env, caplog):
    e2 = {**env, **OVR}
    with caplog.at_level(logging.WARNING, logger="px.llm_providers"):
        assert lc.save({"provider": "openrouter", "key": KEY, "model": "dear/model"}, cfg, e2)["model"] == "dear/model"
        assert lc.resolve(cfg, e2).model == "dear/model"
    assert "BYPASSED" in caplog.text and "dear/model" in caplog.text and KEY not in caplog.text
    # the override goes away: the stored choice is neither usable nor silently kept as fine
    assert lc.resolve(cfg, env) is None and lc.view(cfg, env)["price_blocked"] == "price_over"
    assert lc.route(cfg, env) == "http"


def test_a_stored_model_stops_resolving_when_its_price_goes_over_or_missing(cfg, cache, env):
    lc.save({"provider": "openrouter", "key": KEY, "model": "cheap/model"}, cfg, env)
    assert lc.resolve(cfg, env) is not None
    dear = {"data": [{"id": "cheap/model", "pricing": {"prompt": "0.000002", "completion": "0.000009"}}]}
    lpr.refresh(cache, fetcher=lambda: dear)
    assert lc.resolve(cfg, env) is None and lc.view(cfg, env)["price_blocked"] == "price_over"
    cache.unlink()
    assert lc.resolve(cfg, env) is None and lc.view(cfg, env)["price_blocked"] == "price_unknown"
    assert KEY not in repr(lc.view(cfg, env))


def test_save_resolve_and_view_make_no_request(cfg, env, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network in the selection path")
    monkeypatch.setattr(lpr, "fetch_openrouter", boom)
    monkeypatch.setattr(httpx, "Client", boom)
    monkeypatch.setattr(httpx, "AsyncClient", boom)
    monkeypatch.setattr(threading, "Thread", boom)
    lc.save({"provider": "openrouter", "key": KEY, "model": "cheap/model"}, cfg, env)
    with pytest.raises(lc.ConfigError):
        lc.save({"model": "not/listed"}, cfg, env)
    assert lc.resolve(cfg, env) is not None and lc.view(cfg, env)["price_blocked"] == ""
    tree = ast.parse((ROOT / "projectx_desk" / "llm_config.py").read_text(encoding="utf-8"))
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} | {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert not names & {"refresh", "refresh_in_background", "fetch_openrouter", "httpx"}


# ---- refresh ---------------------------------------------------------------------------------------------------------------------

def test_refresh_keeps_hand_entered_sections_and_survives_a_bad_reply(cache):
    d = json.loads(cache.read_text())
    d["prices"]["openai"] = {"gpt-4.1-mini": "0.60", "gpt-5": "10"}
    cache.write_text(json.dumps(d))
    assert lpr.check(lp.preset("openai"), "gpt-4.1-mini", cache, {}) == "" and lpr.check(lp.preset("openai"), "gpt-5", cache, {}) == "price_over"
    assert lpr.refresh(cache, fetcher=lambda: MODELS) == 3
    assert lpr.lookup("openai", "gpt-4.1-mini", cache) == Decimal("0.60")
    before = cache.read_text()
    for bad in ({}, {"data": []}, {"data": [{"id": "x/y"}]}, None, "junk"):
        with pytest.raises(lpr.PriceError) as e:
            lpr.refresh(cache, fetcher=lambda b=bad: b)
        assert e.value.code == "empty"

    def down():
        raise lpr.PriceError("unreachable")
    with pytest.raises(lpr.PriceError):
        lpr.refresh(cache, fetcher=down)
    assert cache.read_text() == before and not list(cache.parent.glob(".llm_prices.*"))


def test_fetch_is_one_public_get_with_no_key_and_fixed_codes():
    seen = []

    def ok(req):
        seen.append(req)
        return httpx.Response(200, json=MODELS)
    assert lpr.fetch_openrouter(httpx.MockTransport(ok)) == MODELS
    assert len(seen) == 1 and seen[0].method == "GET" and str(seen[0].url) == lpr.MODELS_URL
    assert "authorization" not in seen[0].headers and "x-api-key" not in seen[0].headers
    cases = ((lambda r: httpx.Response(500), "bad_status"), (lambda r: httpx.Response(302, headers={"location": "https://evil.example/"}), "bad_status"),
             (lambda r: httpx.Response(200, content=b"<html>"), "bad_json"),
             (lambda r: httpx.Response(200, content=b"x" * (lpr.MODELS_MAX + 1)), "too_big"))
    for handler, code in cases:
        with pytest.raises(lpr.PriceError) as e:
            lpr.fetch_openrouter(httpx.MockTransport(handler))
        assert e.value.code == code and code in lpr.FETCH_CODES

    def dead(req):
        raise httpx.ConnectError("x")
    with pytest.raises(lpr.PriceError) as e:
        lpr.fetch_openrouter(httpx.MockTransport(dead))
    assert e.value.code == "unreachable"


def test_background_refresh_is_single_flight_rate_limited_and_can_be_off(tmp_path, monkeypatch):
    p, gate, calls = tmp_path / "bg.json", threading.Event(), []

    def slow():
        calls.append(1)
        gate.wait(5)
        return MODELS
    assert lpr.refresh_in_background(p, {"PX_LLM_PRICE_REFRESH": "0"}, slow) is False and not calls
    assert lpr.refresh_in_background(p, {}, slow) is True                  # returns at once: the fetch is still waiting
    assert lpr.refresh_in_background(p, {}, slow) is False                 # one at a time
    gate.set()
    for t in threading.enumerate():
        if t.name == "px-llm-prices":
            t.join(5)
    assert calls == [1] and lpr.lookup("openrouter", "cheap/model", p) == Decimal("0.2")
    assert lpr.refresh_in_background(p, {}, slow) is False                 # and at most once a minute
    monkeypatch.setattr(lpr, "_bg", {"running": False, "last": None})

    def down():
        raise lpr.PriceError("timeout")
    assert lpr.refresh_in_background(tmp_path / "x.json", {}, down) is True
    for t in threading.enumerate():
        if t.name == "px-llm-prices":
            t.join(5)
    assert not (tmp_path / "x.json").exists() and lpr._bg["running"] is False


def test_cli_refresh_command(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PX_LLM_PRICES", str(tmp_path / "cli.json"))
    real = lpr.refresh
    monkeypatch.setattr(lpr, "refresh", lambda: real(fetcher=lambda: MODELS))
    assert lpr.main() == 0
    assert "3 OpenRouter models priced, 2 at or under $1.50" in capsys.readouterr().out

    def down():
        raise lpr.PriceError("unreachable")
    monkeypatch.setattr(lpr, "refresh", down)
    assert lpr.main() == 1 and "unreachable" in capsys.readouterr().err


# ---- the route: refused with the fixed code, and the handler never fetches inline --------------------------------------

def test_route_refuses_with_a_fixed_code_and_only_kicks_a_background_refresh(monkeypatch, tmp_path):
    kicked = []
    monkeypatch.setattr(lpr, "refresh_in_background", lambda *a, **k: kicked.append(1) or False)
    monkeypatch.setattr(lpr, "fetch_openrouter", lambda *a, **k: (_ for _ in ()).throw(AssertionError("inline fetch")))
    with make(monkeypatch, tmp_path, lambda req: httpx.Response(500)) as (c, tok):
        r = post(c, tok, "/api/llm/config", {"provider": "openrouter", "key": KEY, "model": "not/listed"})
        assert r.status_code == 400 and r.json() == {"detail": "price_unknown"} and kicked == [1]
        assert c.get("/api/llm/config").json()["configured"] is False
        assert c.get("/api/chat/state").json() == {"enabled": False}
        r = post(c, tok, "/api/llm/config", {"provider": "openrouter", "key": KEY})          # the seeded test cache prices the default
        assert r.status_code == 200 and r.json()["price_blocked"] == "" and KEY not in r.text and kicked == [1]


def test_module_reaches_no_desk_internals():
    tree = ast.parse((ROOT / "projectx_desk" / "llm_prices.py").read_text(encoding="utf-8"))
    mods = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    assert not (mods | names) & {"guard", "client", "hub", "mcp", "app", "state", "subprocess"}
    assert not any(isinstance(n, ast.Attribute) and n.attr in ("write", "post", "put", "patch", "delete") for n in ast.walk(tree))
