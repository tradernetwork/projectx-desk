"""Where the cost ceiling gets its prices: a JSON cache file, read offline, refreshed out of band.

`llm_providers.price_ok(slug, price, ceiling)` is the pure rule (a known price at or under $1.50 per million tokens, else no).
This module is the price SOURCE and the thin caller that `llm_config` uses when a model is chosen (`save`) and used (`resolve`):

* `data/llm_prices.json` (`PX_LLM_PRICES`) holds `{"fetched": <epoch>, "prices": {<provider id>: {<model>: "<USD per million>"}}}`.
  Reading it is a small local file read: no request is ever made by `lookup`, `check`, `llm_config.save` or a route handler.
* REFRESH: `python -m projectx_desk.llm_prices` (or `refresh()`) does ONE public GET of OpenRouter's model list (no key sent, no
  redirect, 8 MB cap) and rewrites the `openrouter` section atomically. `refresh_in_background()` does the same on a daemon thread
  (single flight, at most once a minute) and returns at once; the app calls it when a save was refused for an unknown price and when
  an OpenRouter sign-in starts, so the UI never waits on the network. `PX_LLM_PRICE_REFRESH=0` turns the background refresh off.
* Only OpenRouter publishes a machine-readable price list, so only the `openrouter` section is filled by a refresh. For the other
  hosted presets (OpenAI, Venice, Anthropic) a price is known only if the trader wrote it into the file by hand under that
  provider's id; a refresh keeps those sections. Nothing is guessed from another provider's list.
* UNKNOWN FAILS CLOSED: no file, a garbled file, a model that is not listed or a price that does not parse all refuse, with a
  message that names `PX_LLM_PRICE_CEILING_OVERRIDE` (`=off` bypasses the ceiling; every bypass is logged by `price_ok`).
* Local runtimes, a custom endpoint, a self-hosted agent and the CLIs are not priced: the ceiling is for hosted, pay-per-token presets.

Imports no guard, client, hub, mcp or app.
"""
import json
import logging
import os
import sys
import tempfile
import threading
import time
from decimal import Decimal
from pathlib import Path

from . import llm_providers as lp

log = logging.getLogger("px.llm_prices")

ROOT = Path(__file__).resolve().parent.parent
MODELS_URL = "https://openrouter.ai/api/v1/models"
MODELS_MAX = 8_000_000            # bytes of the model list
MAX_FILE = 4_000_000              # bytes of the cache file
MAX_MODELS = 5000
REFRESH_COOLDOWN_S = 60.0
CODES = ("price_unknown", "price_over")
FETCH_CODES = ("timeout", "unreachable", "bad_status", "too_big", "bad_json", "empty", "write_failed")


class PriceError(Exception):
    """`code` is a fixed word from FETCH_CODES."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def cache_path(environ=None):
    env = os.environ if environ is None else environ
    raw = (env.get("PX_LLM_PRICES") or "").strip()
    return Path(raw) if raw else ROOT / "data" / "llm_prices.json"


# ---- the pure rule over (slug, price, ceiling) ----------------------------------------------------------------------------

def decide(slug, price, ceiling=lp.PRICE_CEILING_USD_PER_M, environ=None):
    """"" when the model may be used, else a fixed code: `price_unknown` (no usable price) or `price_over` (above the ceiling).
    Pure: `llm_providers.price_ok` decides (and logs an override); this only names the reason."""
    if lp.price_ok(slug, price, ceiling, environ=environ):
        return ""
    d = lp._decimal(price)
    return "price_unknown" if d is None or d < 0 else "price_over"


def message(code):
    """Plain words for the UI. Names the override variable, never a key."""
    cap = f"${lp.PRICE_CEILING_USD_PER_M} per million tokens"
    if code == "price_over":
        return (f"That model costs more than the desk's ceiling of {cap}. Pick a cheaper model, or set "
                f"{lp.PRICE_OVERRIDE_ENV}=off to allow it.")
    return (f"The desk does not know that model's price, so it cannot check it against the ceiling of {cap}. Refresh the price "
            f"list (python -m projectx_desk.llm_prices) and save again, or set {lp.PRICE_OVERRIDE_ENV}=off to allow it.")


# ---- the cache file (offline) -----------------------------------------------------------------------------------------------

def read_cache(path=None, environ=None):
    """{"fetched": float or None, "prices": {provider: {slug: Decimal}}}. A missing, oversized or garbled file is an EMPTY cache;
    an entry that is not a valid slug with a finite, non-negative price is dropped (so it reads as unknown)."""
    empty = {"fetched": None, "prices": {}}
    try:
        p = Path(path or cache_path(environ))
        if p.stat().st_size > MAX_FILE:
            return empty
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(d, dict) or not isinstance(d.get("prices"), dict):
        return empty
    out = {}
    for prov, table in d["prices"].items():
        if not isinstance(prov, str) or lp.preset(prov) is None or not isinstance(table, dict):
            continue
        rows = {}
        for slug, raw in list(table.items())[:MAX_MODELS]:
            price = lp._decimal(raw)
            if isinstance(slug, str) and lp.MODEL_OK.match(slug) and price is not None and price >= 0:
                rows[slug] = price
        out[prov] = rows
    f = d.get("fetched")
    return {"fetched": float(f) if isinstance(f, (int, float)) and not isinstance(f, bool) else None, "prices": out}


def lookup(provider, slug, path=None, environ=None):
    """The cached price (USD per million tokens, a Decimal) of `slug` at `provider`, or None when it is not known. No request."""
    return read_cache(path, environ)["prices"].get(provider, {}).get(slug)


def priced(p):
    """Is this preset under the ceiling at all? Hosted, fixed-URL, pay-per-token HTTP presets only."""
    return p is not None and p.kind == lp.HTTP and not p.url_editable and not p.is_local


def check(p, model, path=None, environ=None, ceiling=lp.PRICE_CEILING_USD_PER_M):
    """The thin caller: "" or a code from CODES for preset `p` and `model` (blank = the preset's default). A file read, no request."""
    if not priced(p):
        return ""
    slug = (model or "").strip() or p.default_model
    return decide(slug, lookup(p.id, slug, path, environ), ceiling, environ)


def _write(path, doc):
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".llm_prices.", suffix=".tmp")
    except OSError:
        raise PriceError("write_failed") from None
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            print(json.dumps(doc, indent=0, sort_keys=True), file=f)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise PriceError("write_failed") from None


# ---- refresh (the only network path; never called from save, resolve, view or inside a route handler) ---------------------

def fetch_openrouter(transport=None, timeout=10.0):
    """One public GET of OpenRouter's model list. No key, no redirect, size cap. Returns the parsed JSON or raises PriceError."""
    import httpx
    buf = bytearray()
    try:
        with httpx.Client(transport=transport, follow_redirects=False, timeout=timeout, trust_env=False) as c:
            with c.stream("GET", MODELS_URL, headers={"Accept": "application/json"}) as r:
                if r.status_code != 200:
                    raise PriceError("bad_status")
                for chunk in r.iter_bytes():
                    buf.extend(chunk)
                    if len(buf) > MODELS_MAX:
                        raise PriceError("too_big")
    except httpx.TimeoutException:
        raise PriceError("timeout") from None
    except httpx.HTTPError:
        raise PriceError("unreachable") from None
    try:
        return json.loads(bytes(buf))
    except ValueError:
        raise PriceError("bad_json") from None


def refresh(path=None, environ=None, fetcher=fetch_openrouter, now=time.time):
    """Fetch OpenRouter's prices and rewrite the `openrouter` section of the cache (other sections are kept). Returns how many
    models have a known price. Raises PriceError; a reply with no priced model is `empty` and leaves the old file alone."""
    path = Path(path or cache_path(environ))
    prices = {s: v for s, v in lp.openrouter_prices(fetcher()).items() if v is not None and v >= 0}
    if not prices:
        raise PriceError("empty")
    old = read_cache(path)["prices"]
    old["openrouter"] = dict(list(sorted(prices.items()))[:MAX_MODELS])
    doc = {"fetched": float(now()), "source": MODELS_URL, "unit": "USD per million tokens, max(prompt, completion)",
           "prices": {prov: {s: format(v.normalize(), "f") for s, v in rows.items()} for prov, rows in old.items()}}
    _write(path, doc)
    return len(old["openrouter"])


_bg_lock = threading.Lock()
_bg = {"running": False, "last": None}


def refresh_in_background(path=None, environ=None, fetcher=fetch_openrouter):
    """Start one refresh on a daemon thread and return at once. True when a thread was started; False when one is running, one
    ran in the last minute, or `PX_LLM_PRICE_REFRESH=0`. A failure is logged as a fixed code and changes nothing."""
    env = os.environ if environ is None else environ
    if (env.get("PX_LLM_PRICE_REFRESH") or "").strip().lower() in ("0", "false", "no", "off"):
        return False
    with _bg_lock:
        t = time.monotonic()
        if _bg["running"] or (_bg["last"] is not None and t - _bg["last"] < REFRESH_COOLDOWN_S):
            return False
        _bg["running"], _bg["last"] = True, t

    def work():
        try:
            n = refresh(path, environ, fetcher)
            log.info("llm price list refreshed: %d models", n)
        except PriceError as e:
            log.warning("llm price list refresh failed: %s", e.code)
        except Exception:  # noqa: BLE001  (a daemon thread must not die loudly; the cache simply stays as it was)
            log.warning("llm price list refresh failed: error")
        finally:
            with _bg_lock:
                _bg["running"] = False

    threading.Thread(target=work, name="px-llm-prices", daemon=True).start()
    return True


def main(argv=None):
    """`python -m projectx_desk.llm_prices`: refresh the cache once and say how many models are priced."""
    try:
        n = refresh()
    except PriceError as e:
        print(f"price list refresh failed: {e.code}", file=sys.stderr)
        return 1
    cache = read_cache()
    under = sum(1 for v in cache["prices"].get("openrouter", {}).values() if v <= Decimal(lp.PRICE_CEILING_USD_PER_M))
    print(f"{n} OpenRouter models priced, {under} at or under ${lp.PRICE_CEILING_USD_PER_M} per million tokens -> {cache_path()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
