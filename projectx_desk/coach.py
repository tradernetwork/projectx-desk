"""Habit coach, stage 1: decides whether to nudge the trader unprompted, and with which fixed template. PURE, no I/O.

READ-ONLY by construction, in notify.py's style. It takes a state dict shaped like `/ai/state` (read-only), a small event history the
caller keeps, and `now_ms`. It imports nothing from the guard, client, limits, hub, mcp or app (test pinned) and has no way to place,
cancel, flatten, halt or clear anything. NOT wired into app.py in this stage: nothing calls it yet.

It is about HABITS, not signals. A nudge says what happened, with plain numbers; it never grades the idea and never says what to do.
Text comes only from the fixed templates below. The only variable parts are a contract ROOT (^[A-Z0-9]{1,5}$), LONG/SHORT, and small
integers. A bad value never becomes text: the nudge is dropped. Unknown (None, NA, non-finite) is never read as zero: no data, no nudge.

State keys read (all optional, anything missing is unknown): feed{market,user,seeded,market_age_s}, quote{age_s}, mode{halt},
positions[{contract,side,size}], orders[{contract,side,type,status,size}], risk{open_contracts,orders_today,open_pnl},
bias{direction}.
Events the caller passes (list of dicts, t in epoch ms): {"kind": "OPEN"|"ENTRY"|"ADD"|"LOSS"|"NUDGED", "t", "root", "dir" (ENTRY, LONG|SHORT),
"key" (NUDGED: the Nudge.key that was shown)}. The caller records them; this module only reads them.
"""
import math
import re
from typing import NamedTuple

# Thresholds. Each is a habit marker, not a trading rule; none touches the guard, sizing or any limit.
NO_STOP_S = 30                # an open position with no covering stop for more than this many seconds
REENTRY_MIN = 10              # a same-contract entry within this many minutes of a realized loss
ENTRY_FRESH_S = 120           # an entry or add event older than this is history, not news
OVERTRADE_SOFT = 10           # default soft count of orders today; the caller may inject its own
MAX_QUOTE_AGE_S = 20.0        # a quote older than this is stale (same figure as notify.py)
FEED_DOWN_S = 30.0            # a market feed silent for longer than this is down (same figure as notify.py)

# Cooldown per kind, seconds. Keys repeat per contract root, so a cooldown is per (kind, root).
COOLDOWN_S = {"NO_STOP": 120, "SIZE_CREEP": 300, "SCALE_IN": 300, "REENTRY_AFTER_LOSS": 600, "AGAINST_BIAS": 600, "OVERTRADE": 1800}
# Highest priority first: the one thing most likely to hurt wins.
PRIORITY = ("NO_STOP", "SIZE_CREEP", "SCALE_IN", "REENTRY_AFTER_LOSS", "AGAINST_BIAS", "OVERTRADE")

TEMPLATES = {
    "NO_STOP": "{root} {dir} has had no stop for {n} s.",
    "REENTRY_AFTER_LOSS": "New {root} entry {n} min after a loss on {root}.",
    "SCALE_IN": "Added to {root} {dir} while it is down. Contracts now {n}.",
    "AGAINST_BIAS": "{root} {dir} entry against the {bias} read.",
    "SIZE_CREEP": "Open contracts {n}, plan allows {m}.",
    "OVERTRADE": "{n} orders today, soft limit {m}.",
}

_ROOT_RE = re.compile(r"^[A-Z0-9]{1,5}$")
_CID_RE = re.compile(r"^CON\.[A-Za-z0-9._]{1,40}$")
_DIRS = ("LONG", "SHORT")
_STOP_TYPES = ("STOP", "STOPLIMIT", "TRAIL")
_LIVE_STATUS = ("OPEN", "PENDING")
_CLOSING = {"LONG": "SELL", "SHORT": "BUY"}
_MAX_INT = 100000


class Nudge(NamedTuple):
    kind: str
    key: str          # dedupe key, also the notification tag
    text: str
    data: dict        # the same small numbers and enums the text carries, nothing else


def root_of(cid):
    """Contract root from CON.F.US.MES.Z26 -> MES; anything that does not look right -> None."""
    if not isinstance(cid, str) or not _CID_RE.match(cid):
        return None
    parts = cid.split(".")
    return parts[3] if len(parts) >= 5 and _ROOT_RE.match(parts[3]) else None


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _int(v):
    """A small non-negative whole number, else None."""
    x = _num(v)
    return int(x) if x is not None and x >= 0 and x == int(x) and x <= _MAX_INT else None


def _root(v):
    return v if isinstance(v, str) and _ROOT_RE.match(v) else None


def _dir(v):
    return v if v in _DIRS else None


def _get(d, *path):
    for p in path:
        d = d.get(p) if isinstance(d, dict) else None
    return d


def _nudge(kind, root, text, data):
    key = f"coach:{kind}:{root}" if root else f"coach:{kind}"
    return Nudge(kind, key, text, data)


def readable(state, now_ms=None):
    """True only when the read can be trusted: feeds up, seeded, quote fresh, not halted. Unknown is not readable."""
    if not isinstance(state, dict):
        return False
    if _get(state, "feed", "market") != "UP" or _get(state, "feed", "user") != "UP" or _get(state, "feed", "seeded") is not True:
        return False
    mage = _num(_get(state, "feed", "market_age_s"))
    if mage is not None and mage > FEED_DOWN_S:
        return False
    qage = _num(_get(state, "quote", "age_s"))
    if qage is None or qage > MAX_QUOTE_AGE_S:
        return False
    return _get(state, "mode", "halt") in (False, None) and isinstance(state.get("positions"), list)


def _positions(state):
    """[(root, dir, size)] for each readable open position; an unreadable one is skipped, never guessed."""
    out = []
    for p in state.get("positions") or []:
        root, d, size = root_of(_get(p, "contract")), _dir(_get(p, "side")), _num(_get(p, "size"))
        if root and d and size is not None and size > 0:
            out.append((root, d, size))
    return out


def _covered(state, root, d, size):
    orders = state.get("orders")
    if not isinstance(orders, list):
        return None                                   # unknown: never claim "no stop" on an unread order list
    for o in orders:
        osz = _num(_get(o, "size"))
        if (root_of(_get(o, "contract")) == root and _get(o, "side") == _CLOSING[d] and _get(o, "type") in _STOP_TYPES
                and _get(o, "status") in _LIVE_STATUS and osz is not None and osz >= size):
            return True
    return False


def _fresh(events, kind, now_ms):
    """Events of `kind` no older than ENTRY_FRESH_S and not in the future, newest first."""
    out = []
    for e in events:
        t = _num(_get(e, "t"))
        if isinstance(e, dict) and e.get("kind") == kind and t is not None and 0 <= now_ms - t <= ENTRY_FRESH_S * 1000:
            out.append(e)
    return sorted(out, key=lambda e: -e["t"])


def _no_stop(state, events, now_ms, lim):
    for root, d, size in _positions(state):
        if _covered(state, root, d, size) is not False:
            continue
        opened = [e["t"] for e in events if isinstance(e, dict) and e.get("kind") == "OPEN" and e.get("root") == root and _num(e.get("t")) is not None
                  and e["t"] <= now_ms]
        if not opened:
            continue                                  # no proof of how long: unknown, not a nudge
        n = int((now_ms - max(opened)) // 1000)
        if n > NO_STOP_S:
            return _nudge("NO_STOP", root, TEMPLATES["NO_STOP"].format(root=root, dir=d, n=n), {"root": root, "dir": d, "seconds": n})


def _size_creep(state, events, now_ms, lim):
    mx, n = _int(lim.get("max_contracts")), _int(_get(state, "risk", "open_contracts"))
    if mx is not None and mx > 0 and n is not None and n > mx:
        return _nudge("SIZE_CREEP", None, TEMPLATES["SIZE_CREEP"].format(n=n, m=mx), {"contracts": n, "max": mx})


def _scale_in(state, events, now_ms, lim):
    pnl = _num(_get(state, "risk", "open_pnl"))
    if pnl is None or pnl >= 0:
        return None
    held = {r: (d, s) for r, d, s in _positions(state)}
    for e in _fresh(events, "ADD", now_ms):
        root = _root(e.get("root"))
        n = _int(held[root][1]) if root in held else None
        if root and n is not None:
            d = held[root][0]
            return _nudge("SCALE_IN", root, TEMPLATES["SCALE_IN"].format(root=root, dir=d, n=n), {"root": root, "dir": d, "contracts": n})


def _reentry(state, events, now_ms, lim):
    for e in _fresh(events, "ENTRY", now_ms):
        root = _root(e.get("root"))
        if not root:
            continue
        gaps = [e["t"] - x["t"] for x in events if isinstance(x, dict) and x.get("kind") == "LOSS" and x.get("root") == root
                and _num(x.get("t")) is not None and 0 < e["t"] - x["t"] <= REENTRY_MIN * 60000]
        if gaps:
            n = int(min(gaps) // 60000)
            return _nudge("REENTRY_AFTER_LOSS", root, TEMPLATES["REENTRY_AFTER_LOSS"].format(root=root, n=n), {"root": root, "minutes": n})


def _against_bias(state, events, now_ms, lim):
    bias = _get(state, "bias", "direction")
    if bias not in _DIRS:
        return None                                   # NA or NEUTRAL: there is no read to be against
    for e in _fresh(events, "ENTRY", now_ms):
        root, d = _root(e.get("root")), _dir(e.get("dir"))
        if root and d and d != bias:
            return _nudge("AGAINST_BIAS", root, TEMPLATES["AGAINST_BIAS"].format(root=root, dir=d, bias=bias), {"root": root, "dir": d, "bias": bias})


def _overtrade(state, events, now_ms, lim):
    soft = _int(lim.get("soft_orders_day")) or OVERTRADE_SOFT
    n = _int(_get(state, "risk", "orders_today"))
    if n is not None and n > soft:
        return _nudge("OVERTRADE", None, TEMPLATES["OVERTRADE"].format(n=n, m=soft), {"orders": n, "soft": soft})


_RULES = {"NO_STOP": _no_stop, "SIZE_CREEP": _size_creep, "SCALE_IN": _scale_in, "REENTRY_AFTER_LOSS": _reentry,
          "AGAINST_BIAS": _against_bias, "OVERTRADE": _overtrade}


def valid(nudge):
    """Last gate before emission: root ^[A-Z0-9]{1,5}$, side LONG/SHORT (or BUY/SELL), integers whole and small. Else the nudge is dropped."""
    if not isinstance(nudge, Nudge) or nudge.kind not in TEMPLATES or not isinstance(nudge.data, dict):
        return False
    for k, v in nudge.data.items():
        if k == "root":
            ok = _root(v) is not None
        elif k == "dir":
            ok = v in _DIRS or v in ("BUY", "SELL")
        elif k == "bias":
            ok = v in _DIRS
        else:
            ok = _int(v) is not None and not isinstance(v, bool)
        if not ok:
            return False
    root = nudge.data.get("root")
    return nudge.key == (f"coach:{nudge.kind}:{root}" if root else f"coach:{nudge.kind}")


def _cooling(events, nudge, now_ms):
    for e in events:
        t = _num(_get(e, "t"))
        if isinstance(e, dict) and e.get("kind") == "NUDGED" and e.get("key") == nudge.key and t is not None and 0 <= now_ms - t < COOLDOWN_S[nudge.kind] * 1000:
            return True
    return False


def decide(state, events, now_ms, limits=None):
    """At most ONE Nudge, highest priority first, or None. Deterministic: the same inputs give the same answer.

    `limits` is caller-injected: `max_contracts` (what the plan allows; absent means SIZE_CREEP stays silent, never a guess) and
    `soft_orders_day` (default OVERTRADE_SOFT). A rule on cooldown (a NUDGED event with the same key inside COOLDOWN_S) is skipped."""
    now = _num(now_ms)
    if now is None or not readable(state, now):
        return None
    events = [e for e in (events or []) if isinstance(e, dict)]
    lim = limits if isinstance(limits, dict) else {}
    for kind in PRIORITY:
        n = _RULES[kind](state, events, now, lim)
        if n is not None and valid(n) and not _cooling(events, n, now):
            return n
    return None
