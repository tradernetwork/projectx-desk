"""projectx tests: the `projectx_desk` package lives one directory up, so put the checkout root on sys.path."""
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import pytest


@pytest.fixture(autouse=True, scope="session")
def _hermetic_env():
    """No test may read the operator's .env.projectx or an exported PX_* shell variable.

    `app.main()` calls `env.load_env_file()`, which writes the real file into `os.environ` for the rest of the
    process. Run from a checkout that has one (the machine that trades does), the bind and MCP refusal tests then
    inherit PX_OPEN_LAN / PX_HOST / PX_MCP_TOKEN and fail, and a genuinely red test hides in that noise.
    PX_NO_ENV_FILE=1 stops the load; the scrub covers an exported variable. A test that wants a value sets it
    itself with monkeypatch.setenv, which runs later and still wins.
    """
    saved = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("PX_")}
    os.environ["PX_NO_ENV_FILE"] = "1"
    try:
        yield
    finally:
        os.environ.pop("PX_NO_ENV_FILE", None)
        os.environ.update(saved)


@pytest.fixture(autouse=True)
def _isolate_runtime_state(tmp_path, monkeypatch):
    """No test may touch the real data/ (audit log, halt file, day state, flow, desk lock). Every path env var the code
    reads points at a per-test tmp dir. A test that sets one itself (monkeypatch.setenv or env=) still wins, because it
    runs after this fixture. Limits() built without from_env falls back to limits.HERE / "data", so that moves too."""
    d = tmp_path / "px_runtime"
    d.mkdir()
    for var, name in (("PX_AUDIT_PATH", "audit.jsonl"), ("PX_STATE_PATH", "day_state.json"),
                      ("PX_INTENT_PATH", "intents.json"), ("PX_HALT_FILE", "HALT"),
                      ("PX_FLOW_FILE", "flow.json"), ("PX_FLOW_DB", "flow.db"), ("PX_TICKS_FILE", "ticks.json"), ("PX_LOCK_FILE", "desk.lock"),
                      ("PX_GRADES_FILE", "indicator_grades.jsonl"), ("PX_BIAS_LOG_FILE", "bias_log.jsonl"), ("PX_VAPID_FILE", "vapid.json"),
                      ("PX_PUSH_FILE", "push_subs.json")):
        monkeypatch.setenv(var, str(d / name))
    from projectx_desk import limits
    monkeypatch.setattr(limits, "HERE", d.parent / "px_root")
    # The cost ceiling fails closed on an unknown price, and many tests pass their own `environ={}`: give every test an OFFLINE
    # price cache at the default location (every hosted preset model at $0.10 per million) and never a background refresh.
    # A test about the ceiling itself passes its own cache path or PX_LLM_PRICES.
    import json
    from projectx_desk import llm_prices, llm_providers
    root = d / "llm_prices_root"          # inside px_runtime: tests that list tmp_path see nothing new
    (root / "data").mkdir(parents=True)
    seed = {p.id: {m: "0.10" for m in {*p.models, p.default_model} if m} for p in llm_providers.PRESETS if llm_prices.priced(p)}
    (root / "data" / "llm_prices.json").write_text(json.dumps({"fetched": 0, "prices": seed}), encoding="utf-8")
    monkeypatch.setattr(llm_prices, "ROOT", root)
    monkeypatch.setenv("PX_LLM_PRICE_REFRESH", "0")
    monkeypatch.setattr(llm_prices, "_bg", {"running": False, "last": None})
