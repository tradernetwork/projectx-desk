"""ProjectX desk web app (FastAPI). Chart data, live ticks, the AI-readable surface, and the human desk actions (stage, place, flatten, stop, halt).

Run:  PROJECTX_USERNAME=... PROJECTX_API_KEY=... python px_app.py   ->  http://127.0.0.1:8600
Binds loopback only and rejects foreign Host / Origin headers (DNS-rebinding and drive-by guard).
Every order write lives in px_guard.py; the routes here only call it, and only a human click reaches place().
"""
import asyncio
import hmac
import json
import mimetypes
import os
import pathlib
import re
import secrets
import sys
import time
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from projectx_desk import digest as px_digest
from projectx_desk import tomorrow_feed as px_tomorrow
from projectx_desk import tomorrow_ledger as px_tledger
from projectx_desk import mapplan_log as px_mapplan
from projectx_desk import grades as px_grades
from projectx_desk import indicators as px_ind
from projectx_desk import respect as px_respect
from projectx_desk import feed as px_feed
from projectx_desk import tapewatch as px_tapewatch
from projectx_desk import flow as px_flow
from projectx_desk import tapelog as px_tapelog
from projectx_desk import tradeday as px_tradeday
from projectx_desk import lock as px_lock
from projectx_desk import datacheck as px_datacheck
from projectx_desk import mcp as px_mcp
from projectx_desk import net as px_net
from projectx_desk import notify as px_notify
from projectx_desk import agui as px_agui
from projectx_desk import chat as px_chat
from projectx_desk import llm_chat as px_llm_chat
from projectx_desk import llm_config as px_llm_cfg
from projectx_desk import llm_login as px_llm_login
from projectx_desk import llm_prices as px_llm_prices
from projectx_desk import llm_providers as px_llm
from projectx_desk import journal as px_journal
from projectx_desk import tradewatch as px_tradewatch
from projectx_desk import thesis as px_thesis
from projectx_desk import push as px_push
from projectx_desk import recorder as px_recorder
from projectx_desk import ticks as px_ticks
from projectx_desk.pub import link as px_pub_link
from projectx_desk import viewprefs as px_viewprefs
from projectx_desk.rh import letf as px_letf, letf_gex as px_letf_gex, state as px_rh
from projectx_desk.rh.guard import Guard as RhGuard, Refused as RhRefused
from projectx_desk.guard import Guard, GuardError
from projectx_desk.limits import Limits
from projectx_desk.client import live_data, PXAuthError, PXClient, PXError, PXNotConfigured, PXRateLimited
from projectx_desk.hub import SignalRHub
from projectx_desk.state import DOWN, RESYNC, LiveState, is_protective_stop, order_view, position_view, ts_ms
from projectx_desk.tradeday import session_start

from projectx_desk import PKG_DIR, ROOT
HERE = PKG_DIR                              # the UI (static/) ships inside the package
def _port():
    return int(os.getenv("CHART_PORT", 8600))   # read at call time so .env.projectx can set it
MAX_SSE = 16
CONTRACT_RE = re.compile(r"^CON\.[A-Za-z0-9._]{1,40}$")
UNIT_SECS = {1: 1, 2: 60, 3: 3600, 4: 86400, 5: 604800, 6: 2592000}


_live_data = live_data


def _truthy(v):
    return str(v or "").strip().lower() in ("1", "true", "yes")


def record_only_enabled(environ=None):
    return _truthy((os.environ if environ is None else environ).get("PX_RECORD_ONLY"))


def record_only_problem(environ=None):
    """Why a recorder must not start, or None. Key names only: a recorder with trading switched on is a misconfigured one."""
    env = os.environ if environ is None else environ
    for k in ("PX_TRADING", "PX_MCP_PLACE"):
        if _truthy(env.get(k)):
            return f"PX_RECORD_ONLY=1 refuses to start: {k} is set. A recorder has no order path; unset {k} (or unset PX_RECORD_ONLY)."
    return None


def create_app(client=None, market_hub=None, user_hub=None, allowed_hosts=None, connect=True, guard=None, limits=None, mcp_token=None,
               operator_token=None, allowed_origins=None, record_only=None, rh=None, pub=None):
    """Build the app. Tests inject a fake client / hubs and set connect=False.

    record_only (default: PX_RECORD_ONLY): a log-only recorder. Only the market hub, the trade tape, the indicator tracker and
    read-only routes exist: no user hub, no Guard, no watchdog, no MCP, no POST route of any kind.

    rh: an injected Robinhood runtime (tests). Default: built unless PX_RH is explicitly off (0/false/no/off). Never in record-only.

    pub: an injected Public sidecar link (tests). Default: from PX_PUB_URL; unset means the feature is absent. Never in record-only:
    a recorder builds no link, registers no route and fetches nothing (Round 36)."""
    rec = record_only_enabled() if record_only is None else bool(record_only)
    if rec:
        why = record_only_problem()
        if why:
            raise SystemExit(why)
        print("RECORD ONLY: no order path", flush=True)
    problem = px_net.bind_problem(os.getenv("PX_HOST", "127.0.0.1"), operator_token or os.getenv("PX_OPERATOR_TOKEN"),
                                  os.getenv("PX_ALLOWED_HOSTS"), px_mcp.weak_token_reason,
                                  open_lan=px_net.open_lan_enabled())
    if problem:       # same rule as main(), so an alternate launcher (uvicorn projectx_desk.app:...) cannot skip it
        raise SystemExit(problem)
    hosts = set(allowed_hosts) if allowed_hosts else px_net.allowed_hosts(_port(), os.getenv("PX_ALLOWED_HOSTS"))
    origins = set(allowed_origins) if allowed_origins else px_net.allowed_origins(hosts, os.getenv("PX_ALLOWED_ORIGINS"))
    op_token = operator_token if operator_token is not None else (os.getenv("PX_OPERATOR_TOKEN") or None)
    if op_token and px_mcp.weak_token_reason(op_token):
        raise SystemExit(f"PX_OPERATOR_TOKEN is not usable ({px_mcp.weak_token_reason(op_token)}); generate one with: openssl rand -hex 32")
    pub_link = None if rec else (pub if pub is not None else px_pub_link.from_env())
    if pub_link is not None:          # key name and a fixed code only: the URL itself is never printed
        print("Public link: on" if pub_link.base else f"Public link off: {pub_link.code}", flush=True)
    holder = {}   # the FastMCP server and its ASGI app, when a usable token is configured

    @asynccontextmanager
    async def lifespan(app):
        c = client or PXClient()
        m = market_hub or SignalRHub(c, "market")
        u = None if rec else (user_hub or SignalRHub(c, "user"))      # a recorder never opens the user hub (account, orders, positions)
        app.state.client, app.state.market = c, m
        for hub in (m, u):
            if hub is not None:
                hub.quiet = lambda: _quiet(app)
        app.state.live = LiveState(m, u, flow_path=(os.getenv("PX_FLOW_DB") or str(ROOT / "data" / "flow.db")) if connect else None,
                                   flow_legacy=(os.getenv("PX_FLOW_FILE") or str(ROOT / "data" / "flow.json")) if connect else None,
                                   ticks_path=(os.getenv("PX_TICKS_FILE") or str(ROOT / "data" / "ticks.json")) if connect else None,
                                   tape=px_tapelog.from_env(ROOT) if connect else None)
        app.state.recorder = None
        if not rec:
            app.state.user = u
            app.state.csrf = secrets.token_urlsafe(32)
            app.state.guard = guard or Guard(c, app.state.live, limits or Limits.from_env(), user_hub=u)
            # "Multiple sessions detected": the gateway logs this session out. Stop opening; reducing paths (flatten, cancel) stay available.
            u.on("GatewayLogout", lambda *a: _on_gateway_logout(app))
            try:
                rcfg = px_recorder.recorder_config()
                app.state.recorder = px_recorder.RecorderCache() if rcfg else None
            except px_recorder.RecorderError as e:
                rcfg, app.state.recorder = None, px_recorder.RecorderCache(f"unavailable ({e.code})")
        else:
            rcfg = None
        app.state.sse = 0
        app.state.boot_error = None
        app.state.rh = None
        app.state.rh_guard = None
        if not rec:                           # Robinhood reads (phase 0): read-only, on unless PX_RH=0, never in a recorder
            try:
                app.state.rh = rh if rh is not None else (await px_rh.open_from_env() if connect else None)
            except Exception as e:  # noqa: BLE001 - a bad PX_RH_URL must not stop the futures desk
                print(f"Robinhood off: {getattr(e, 'code', type(e).__name__)}", flush=True)
            if app.state.rh is not None:
                app.state.rh_guard = RhGuard.from_env(app.state.rh.reader, app.state.rh.reader.client)
                app.state.rh.attach_guard(app.state.rh_guard)
                app.state.rh.start()
        app.state.bars_cache = {}
        async with AsyncExitStack() as stack:
            if holder.get("mcp_app") is not None:
                await stack.enter_async_context(holder["mcp_app"].lifespan(app))
            deadline = asyncio.create_task(_deadline_loop(app)) if connect and not rec else None
            if connect and not rec:
                try:
                    await _boot(app)
                except (PXError, KeyError, IndexError) as e:  # UI still loads; /state.json says why
                    app.state.boot_error = _boot_code(e)
            retry = asyncio.create_task(_boot_retry(app)) if connect and app.state.boot_error else None
            recpoll = None
            if connect and rcfg:
                live = app.state.live
                recpoll = asyncio.create_task(px_recorder.poll_loop(app.state.recorder, rcfg, live.tape_contracts, lambda: live.ticks.sizes))
            notifier_task = None
            if connect and not rec:         # phone alerts: read-only watcher of the desk's own state, full desk only
                notifier_task = asyncio.create_task(_notify_task(app))
            roots = px_ind.parse_roots(os.getenv("PX_TRACK_ROOTS")) if connect else []
            app.state.track_task = asyncio.create_task(_track_loop(app, roots)) if roots else None
            app.state.bias_task = asyncio.create_task(_bias_log_loop(app)) if roots else None
            app.state.tledger_task = asyncio.create_task(_tomorrow_ledger_loop(app)) if roots else None
            app.state.mapplan_task = asyncio.create_task(_mapplan_shadow_loop(app)) if roots else None
            app.state.journal_task = asyncio.create_task(_journal_loop(app)) if connect and not rec else None
            app.state.tapewatch_task = asyncio.create_task(px_tapewatch.loop(app, _quiet)) if roots else None
            app.state.reseed_loop_task = asyncio.create_task(_reseed_loop(app)) if connect and not rec else None
            app.state.rh_track_task = asyncio.create_task(_rh_track_loop(app)) if app.state.rh_guard is not None else None
            app.state.tradewatch_task = asyncio.create_task(_tradewatch_loop(app)) if connect and not rec and px_tradewatch.config()[0] else None
            yield
            if app.state.rh is not None:
                await app.state.rh.stop()
            for name in ("bias_task", "tledger_task", "mapplan_task", "journal_task", "reseed_loop_task", "tapewatch_task", "rh_track_task", "tradewatch_task"):
                if getattr(app.state, name, None) is not None:
                    getattr(app.state, name).cancel()
            if notifier_task is not None:
                notifier_task.cancel()
            if app.state.track_task is not None:
                app.state.track_task.cancel()
            if retry is not None:
                retry.cancel()
            if recpoll is not None:
                recpoll.cancel()
            if deadline is not None:
                deadline.cancel()
        app.state.live.flow.save()               # a clean stop must not lose the last 30 s of tape (the file is rewritten every 30 s)
        app.state.live.ticks.save()
        if app.state.live.tape is not None:
            app.state.live.tape.close()
        for h in (m, u):
            if h is not None:
                await h.stop()
        if client is None:
            await c.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.pub = pub_link
    app.state.view = None if rec else px_viewprefs.ViewPrefs.from_env()      # display toggles the desk agent may set (Round 38); a recorder has none

    tok = mcp_token if mcp_token is not None else os.getenv("PX_MCP_TOKEN")
    if tok and rec:
        print("MCP not mounted: record-only mode has no MCP", flush=True)
    elif tok:
        why = px_mcp.weak_token_reason(tok)
        if why:
            print(f"MCP not mounted: {why}", flush=True)
        else:
            srv = px_mcp.build_mcp(lambda: app, tok)
            holder["mcp"], holder["mcp_app"] = srv, srv.http_app(path="/")
            app.mount("/mcp", holder["mcp_app"])
            app.state.mcp = srv

    @app.middleware("http")
    async def revalidate_ui(request: Request, call_next):
        """The page and its scripts revalidate on every load (ETag keeps it cheap): a browser holding a new desk.js with an
        old index.html after a restart is a stale desk, and a stale desk is dangerous."""
        resp = await call_next(request)
        p = request.url.path
        if p == "/" or p.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-cache"
        return resp

    @app.middleware("http")
    async def operator_login(request: Request, call_next):
        """With PX_OPERATOR_TOKEN set, every route except /mcp (own bearer) and /healthz needs the login."""
        if op_token and px_net.needs_operator_login(request.url.path) \
                and not px_net.operator_ok(request.headers.get("authorization"), op_token):
            return JSONResponse({"detail": "operator login required"}, status_code=401,
                                headers={"WWW-Authenticate": 'Basic realm="projectx-desk", charset="UTF-8"'})
        return await call_next(request)

    @app.middleware("http")           # defined last, so it runs FIRST: a bad Host never reaches anything else
    async def host_guard(request: Request, call_next):
        if request.headers.get("host") not in hosts:
            return JSONResponse({"detail": "bad host"}, status_code=403)
        origin = request.headers.get("origin")
        if origin and origin not in origins:
            return JSONResponse({"detail": "bad origin"}, status_code=403)
        return await call_next(request)

    @app.get("/healthz", response_class=PlainTextResponse)
    async def healthz():
        return "ok"

    def contract_arg(c):
        if not CONTRACT_RE.match(c or ""):
            raise HTTPException(400, "bad contract")
        return c

    @app.get("/bars")
    async def bars(request: Request, contract: str, unit: int = 2, n: int = 5, limit: int = 1000,
                   end: int | None = None):
        contract_arg(contract)
        if unit not in UNIT_SECS or not 1 <= n <= 1000 or not 1 <= limit <= 20000:
            raise HTTPException(400, "out of range")
        cache = request.app.state.bars_cache
        key = (contract, unit, n, limit, end)
        hit = cache.get(key)
        if hit and time.time() - hit[0] < 2:  # also keeps polling far under 50 req / 30 s
            return hit[1]
        end_dt = datetime.fromtimestamp(end / 1000, timezone.utc) if end else datetime.now(timezone.utc)
        secs = UNIT_SECS[unit] * n
        # 3x covers closed sessions; 10 day floor spans weekends/holidays so short windows still fill `limit`
        start = end_dt - timedelta(seconds=min(max(secs * limit * 3, 10 * 86400), 3650 * 86400))
        try:
            raw = await request.app.state.client.bars({
                "contractId": contract, "live": _live_data(), "startTime": start.isoformat(),
                "endTime": end_dt.isoformat(), "unit": unit, "unitNumber": n, "limit": limit,
                "includePartialBar": not end})
        except PXRateLimited as e:
            raise HTTPException(429, headers={"Retry-After": str(e.retry_after)})
        except PXError as e:
            raise HTTPException(502, str(e))
        out = [{"timestamp": ts_ms(b["t"]), "open": b["o"], "high": b["h"], "low": b["l"],
                "close": b["c"], "volume": b["v"]} for b in reversed(raw)]  # API is newest-first
        if len(cache) >= 200:
            cache.pop(next(iter(cache)))
        cache[key] = (time.time(), out)
        return out

    @app.get("/api/respect")
    async def respect(request: Request, contract: str):
        """Read-only multi-timeframe 'what is price respecting' scan. Cached per closed bar; fixed error codes only."""
        cid = contract_arg(contract)
        try:
            return await px_digest.respect_result(request.app, cid)
        except px_digest.RespectError as e:
            hdr = {"Retry-After": "30"} if e.code == "RATE_LIMITED" else None
            return JSONResponse({"error": e.code}, status_code=429 if e.code == "RATE_LIMITED" else 502, headers=hdr)

    @app.get("/api/indicators")
    async def indicators(request: Request, contract: str = "", tf: str = ""):
        """Read-only: which indicators deserve the chart on this timeframe. Reuses the cached respect scan (no rescan, no
        extra bar fetch beyond what respect_result already does). Fixed codes only; input is never echoed."""
        if not CONTRACT_RE.match(contract or ""):
            return JSONResponse(px_ind.status_payload("error", "BAD_CONTRACT"), status_code=400)
        if tf not in px_respect.TIMEFRAMES:
            return JSONResponse(px_ind.status_payload("error", "BAD_TF"), status_code=400)
        try:
            ev = await _indicators_eval(request.app, contract, tf)
        except px_digest.RespectError as e:
            code = e.code if isinstance(e.code, str) and re.match(r"^[A-Z_]{1,24}$", e.code) else "UPSTREAM_ERROR"
            hdr = {"Retry-After": "30"} if code == "RATE_LIMITED" else None
            return JSONResponse(px_ind.status_payload("error", code, contract, tf),
                                status_code=429 if code == "RATE_LIMITED" else 502, headers=hdr)
        if ev is None:
            return px_ind.status_payload("loading", "", contract, tf)
        return px_ind.payload(contract, tf, ev)

    @app.get("/api/tomorrow")
    async def tomorrow_map(request: Request, contract: str):
        """Read-only Tomorrow's Map for the chart's contract, in futures space. Display only; a fixed status when it cannot be built."""
        contract_arg(contract)
        res = await px_tomorrow.tomorrow_result(request.app, contract)
        if res.get("status") == "OK" and res.get("root"):
            try:
                res = {**res, "record": px_tledger.summarize(px_tledger.load(px_tledger.path_from_env(ROOT)), res["root"])}
            except Exception:  # noqa: BLE001 - the record is advisory
                pass
        return res

    @app.get("/api/bias_board")
    async def bias_board(request: Request):
        """Read-only advisory bias and grade for every tracked root. No input, nothing echoed."""
        return await px_digest.bias_board(request.app)

    @app.get("/api/flow")
    async def flow(request: Request, contract: str, after: Optional[int] = None):
        """Real buy/sell volume per minute from the trade tape. Coverage starts at `since`; `partial` minutes are unreliable.
        `after` (ms) returns only the tail from that minute on, for a poller that already holds the rest."""
        cid = contract_arg(contract)
        snap = request.app.state.live.flow.snapshot(cid, int(time.time() * 1000), after=after)
        rc = getattr(request.app.state, "recorder", None)
        if rc is None:
            return {**snap, "source": "local"}
        snap, used = rc.merge_flow(cid, snap)           # recorder history fills holes only; local complete minutes always win
        return {**snap, "source": "merged" if used else "local", "recorder": rc.status}

    @app.get("/api/tickbars/config")
    async def tickbars_config(request: Request):
        """Configured tick-bar sizes (prints per bar). Numbers only."""
        return {"v": 1, "sizes": list(request.app.state.live.ticks.sizes)}

    @app.get("/api/tickbars")
    async def tickbars(request: Request, contract: str, n: int, limit: int = 500):
        """Tick bars built from the live trade tape: [t,o,h,l,c,v,buy,sell,gap,n] rows, forming bar last. `n` must be configured."""
        cid = contract_arg(contract)
        ticks = request.app.state.live.ticks
        if n not in ticks.sizes:
            return JSONResponse({"error": "bad_n"}, status_code=400)
        snap = ticks.snapshot(cid, n, limit)
        rc = getattr(request.app.state, "recorder", None)
        if rc is None:
            return {**snap, "source": "local"}
        full = ticks.snapshot(cid, n, px_ticks.MAX_BARS + 1)       # merge on the whole series, then cut to the asked length
        merged, used = rc.merge_ticks(cid, n, full)
        if used:
            lim = max(1, min(limit, px_ticks.MAX_BARS + 1))
            merged = {**merged, "bars": merged["bars"][-lim:], "te": merged["te"][-lim:]}
            return {**merged, "source": "merged", "recorder": rc.status}
        return {**snap, "source": "local", "recorder": rc.status}

    if rec:
        # Everything above is a pure read. A recorder stops here: no desk UI, no guard-backed route, no POST route, no static mount.
        @app.get("/")
        async def recorder_status(request: Request):
            st = request.app.state
            return PlainTextResponse("projectx-desk RECORDER\nrecord only: no order path\n"
                                     f"market hub: {'up' if st.market.up else 'down'}\n"
                                     f"tape contracts: {len(st.live.tape_contracts())}\n")
        return app

    @app.get("/")
    async def index():
        return FileResponse(HERE / "static" / "index.html")

    @app.get("/contracts")
    async def contracts(request: Request, q: str = Query("", max_length=20)):
        try:
            cs = await request.app.state.client.search_contracts(q, live=_live_data())
        except PXRateLimited as e:
            raise HTTPException(429, headers={"Retry-After": str(e.retry_after)})
        except PXError as e:
            raise HTTPException(502, str(e))
        return [{"id": c["id"], "name": _safe_name(c.get("name"), c["id"]), "desc": "",   # the gateway's description is free text and is deliberately never forwarded
                 "tick": c["tickSize"], "tickValue": c.get("tickValue")} for c in cs]

    @app.get("/api/callouts")
    async def callouts(request: Request):
        """Read-only analyst futures callouts: allowlisted fields only, no message text. Cached ~20 s."""
        return await px_feed.feed_result(request.app)

    @app.get("/ticks")
    async def ticks(request: Request, contract: str):
        """SSE: `data: {t,p,v,s}` per trade; `event: resync` / `event: down` on interruption."""
        cid = contract_arg(contract)
        st = request.app.state
        if st.sse >= MAX_SSE:
            raise HTTPException(429, "too many streams")

        async def gen():
            st.sse += 1
            q = await st.live.subscribe_ticks(cid)
            try:
                while True:
                    try:
                        t = await asyncio.wait_for(q.get(), 15)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        if await request.is_disconnected():
                            return
                        continue
                    if t is RESYNC:
                        yield "event: resync\ndata: {}\n\n"
                        continue
                    if t is DOWN:
                        yield "event: down\ndata: {}\n\n"
                        continue
                    try:
                        out = {"t": ts_ms(t["timestamp"]), "p": t["price"], "v": t["volume"], "s": t.get("type")}
                    except (KeyError, ValueError, TypeError):
                        continue  # one malformed tick must not kill the stream
                    yield f"data: {json.dumps(out)}\n\n"
            finally:
                st.sse -= 1
                await st.live.unsubscribe_ticks(cid, q)

        return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    if not rec:
        def _rh_block(request: Request, stream: int = 0):
            r = getattr(request.app.state, "rh", None)
            return {"enabled": False} if r is None else r.state.snapshot(stream=bool(stream))

        @app.get("/api/rh/state")
        async def rh_state(request: Request, stream: int = 0):
            return _rh_block(request, stream)

        def _rh_section(name):
            async def route(request: Request, stream: int = 0):
                b = _rh_block(request, stream)
                return b if not b.get("enabled") or "ok" not in b else {"as_of": b["as_of"], name: b[name]}
            return route

        for _name in ("positions", "orders", "approvals"):
            app.add_api_route(f"/api/rh/{_name}", _rh_section(_name), methods=["GET"])

    if pub_link is not None:
        # The Public tab (Round 36): display only. One GET to the loopback sidecar, cached and bounded in pub/link.py. There is no
        # POST, no MCP tool and no chat path for it, and nothing here reaches the guard.
        @app.get("/api/pub/state")
        async def pub_state(request: Request, stream: int = 0):
            return await request.app.state.pub.state(stream=bool(stream))

    @app.get("/state.json")
    async def state_json(request: Request, contract: str | None = None, stream: int = 0):
        """Allowlisted view: numbers, enums and validated names only. No account id, no gateway free text."""
        st = request.app.state
        live = st.live
        q = live.quotes.get(contract) if contract and CONTRACT_RE.match(contract) else None
        keep = ("lastPrice", "bestBid", "bestAsk", "high", "low", "volume", "timestamp")
        return {
            **({"pub": st.pub.health()} if getattr(st, "pub", None) is not None else {}),
            **({"view": st.view.view()} if getattr(st, "view", None) is not None else {}),
            "v": 0,
            "asof": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "boot_error": st.boot_error,
            "quiet": _quiet(request.app),
            "loops": {"deadline_age_s": _deadline_age(request.app)},
            "feed": {"market_up": st.market.up, "user_up": st.user.up,
                     "market_age_s": st.market.feed_age_s(), "user_age_s": st.user.feed_age_s(),
                     "recorder": st.recorder.status if st.recorder is not None else "off",
                     "tape": px_tapewatch.health(request.app)},
            "seeded": {"positions": live.positions_seeded, "trades": live.trades_seeded},
            "account": {"can_trade": live.account.get("canTrade")} if stream else
                       {"can_trade": live.account.get("canTrade"), "simulated": live.account.get("simulated")},
            "halted": st.guard.halted(), "halt_cause": st.guard.halt_cause(), "unknown_order": st.guard.unreconciled(),
            "windows": st.guard.windows(),
            "quote": ({k: q.get(k) for k in keep} if q else None),
            "positions": [position_view(p) for p in live.positions.values()],
            "orders": [order_view(o) for o in live.orders.values()],
            "day_pnl": None if stream else live.day_pnl(),  # None = unknown (not seeded), never zero
        }


    # ---- AI-readable surface (read-only) ------------------------------------------------------

    async def _ai(request: Request, contract, side, risk_pct, stop_k, stream):
        if contract and not CONTRACT_RE.match(contract):
            raise HTTPException(400, "bad contract")
        if side not in ("long", "short") or not 0 < risk_pct <= 1 or not 0.1 <= stop_k <= 10:
            raise HTTPException(400, "bad parameters")
        return await px_digest.build_ai_state(request.app, contract, side=side, risk_pct=risk_pct,
                                              stop_k=stop_k, stream=bool(stream))

    @app.get("/ai/state")
    async def ai_state(request: Request, contract: str | None = None, side: str = "long", risk_pct: float = px_digest.DEFAULT_RISK_PCT,
                       stop_k: float = 1.5, stream: int = 0):
        return await _ai(request, contract, side, risk_pct, stop_k, stream)

    @app.get("/ai/digest", response_class=PlainTextResponse)
    async def ai_digest(request: Request, contract: str | None = None, side: str = "long", risk_pct: float = px_digest.DEFAULT_RISK_PCT,
                        stop_k: float = 1.5, stream: int = 0):
        return px_digest.format_digest(await _ai(request, contract, side, risk_pct, stop_k, stream))

    @app.get("/llms.txt", response_class=PlainTextResponse)
    async def llms():
        return px_digest.LLMS_TXT

    # ---- desk actions (POST): CSRF-protected, all money logic is in px_guard ------------------

    @app.get("/api/csrf")
    async def csrf(request: Request):
        return {"token": request.app.state.csrf}

    def post_gate(request: Request):
        """Every POST: Origin present and equal, JSON only, per-session token, not cross-site."""
        if request.headers.get("origin") not in origins:
            raise HTTPException(403, "origin required")
        if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
            raise HTTPException(403, "cross-site")
        if not request.headers.get("content-type", "").startswith("application/json"):
            raise HTTPException(415, "json only")
        if not hmac.compare_digest(request.headers.get("x-px-csrf", ""), request.app.state.csrf):
            raise HTTPException(403, "bad csrf token")

    async def body(request: Request):
        post_gate(request)
        try:
            b = await request.json()
        except ValueError:
            raise HTTPException(400, "bad json")
        if not isinstance(b, dict):
            raise HTTPException(400, "object expected")
        return b

    def ticket_view(t, g):
        return {"ticket_id": t.ticket_id, "hash8": t.hash8, "state": t.state,
                "ttl_s": g.ttl_s(t), "readback": dict(t.readback),
                "stop_plan": t.stop_plan["mode"], "account_suffix": t.account_suffix,
                "acked": t.acked, "stop_state": t.stop_state, "entry_status": g.entry_status(t)}

    @app.post("/api/preview")
    async def api_preview(request: Request):
        b = await body(request)
        g = request.app.state.guard
        try:
            if b.get("source") == "callout" and not g.limits.feed_stage:
                raise HTTPException(403, "callout staging is off (PX_FEED_STAGE=1 enables)")
            qty = b.get("qty")                      # manual BUY/SELL: the trader's own contracts; the risk is derived, every check still runs
            if qty is not None and (isinstance(qty, bool) or not isinstance(qty, int)):
                raise HTTPException(400, "qty must be a whole number")
            rd = b.get("risk_dollars")
            scale = None
            if qty is None and rd is None and b.get("risk_pct") is not None:
                rd, scale = await px_digest.scaled_risk(request.app, b.get("contract"), float(b["risk_pct"]))
            sp = b.get("stop_price")
            if sp is None and b.get("stop_ticks") is not None:
                sp = await g.stop_from_ticks(b.get("contract"), (b.get("side") or "").lower(), b["stop_ticks"])
            p = await g.preview(contract_id=b.get("contract"), side=b.get("side"), stop_price=sp, risk_dollars=rd,
                                order_type=b.get("order_type", "market"), entry=b.get("entry"), origin="ui", qty=qty)
        except (TypeError, ValueError, GuardError) as e:
            raise HTTPException(400, str(e)[:80])
        if p.ok and p.ticket is not None and b.get("source") == "callout":
            # the idea came from the analyst feed: say so in the audit, so callout-origin tickets can be measured apart (Round 10)
            g._audit("stage_source", ticket=p.ticket.hash8, origin="ui", code="callout", sha8=p.ticket.hash8)
        return {"ok": p.ok, "placeable": p.placeable, "reasons": p.reasons,
                "verdict": [{"check": n, "ok": ok, "detail": d} for n, ok, d in p.verdict],
                "sizing": p.sizing, "ticket": ticket_view(p.ticket, g) if p.ticket else None,
                "scale": ({"multiplier": scale["multiplier"], "reasons": scale["reasons"]} if scale else None)}

    @app.post("/api/readiness")
    async def api_readiness(request: Request):
        """Read-only: the same checks as /api/preview, no ticket staged. Lets the manual BUY/SELL say why it would refuse."""
        b = await body(request)
        g = request.app.state.guard
        qty, side = b.get("qty"), str(b.get("side") or "").lower()
        if isinstance(qty, bool) or not isinstance(qty, int) or side not in ("long", "short"):
            raise HTTPException(400, "qty (whole number) and side (long|short) required")
        c = b.get("contract")
        contract_arg(c)
        sp = await g.stop_from_ticks(c, side, b.get("stop_ticks")) if isinstance(b.get("stop_ticks"), int) else None
        return await g.readiness(contract_id=c, side=side, stop_price=sp, qty=qty)

    @app.post("/api/place")
    async def api_place(request: Request):
        b = await body(request)
        g = request.app.state.guard
        r = await g.place(str(b.get("ticket_id", "")), origin="ui", confirm_hash=str(b.get("confirm_hash", "")))
        return {"ok": r.ok, "state": r.state, "acked": r.acked, "order_id": r.order_id,
                "error_code": r.error_code, "reasons": list(r.reasons),
                "note": "ACK means the broker accepted the order. It is not a fill." if r.acked else None}

    @app.post("/api/flatten")
    async def api_flatten(request: Request):
        b = await body(request)
        c = b.get("contract")
        if c is not None:
            contract_arg(c)
        r = await request.app.state.guard.flatten(contract_id=c, origin="ui")
        return {"flat": r.flat, "orphan_orders": r.orphan_orders, "reasons": list(r.reasons)}

    @app.post("/api/cancel")
    async def api_cancel(request: Request):
        """Cancel a resting LIMIT entry by its ticket id. Human click only: there is no MCP tool. Sim only; refuses a filled entry, a stop,
        or any order the ticket does not own, with a fixed code. Allowed while halted (it only reduces exposure)."""
        b = await body(request)
        tid = b.get("ticket_id")
        if not isinstance(tid, str) or not 1 <= len(tid) <= 64:
            raise HTTPException(400, "ticket_id required")
        g = request.app.state.guard
        r = await g.cancel_entry(tid, origin="ui")
        t = g.tickets.get(tid)
        return {"ok": r.ok, "code": r.code, "entry_status": g.entry_status(t) if t is not None else None}

    @app.post("/api/stop")
    async def api_stop(request: Request):
        """Tighten the working stop. Human click only: there is no MCP equivalent. Never widens."""
        b = await body(request)
        c = b.get("contract")
        contract_arg(c)
        try:
            price = float(b.get("stop_price"))
        except (TypeError, ValueError):
            raise HTTPException(400, "stop_price must be a number")
        r = await request.app.state.guard.move_stop(c, price, origin="ui")
        return {"ok": r.ok, "stop_price": r.stop_price, "reason": r.reason}

    @app.post("/api/trail")
    async def api_trail(request: Request):
        """Swap the working stop for a trailing stop `distance` points behind the market. Human click only, same gate as /api/stop; tightens only.
        The MCP tool is a separate, default-OFF switch (PX_MCP_TRAIL)."""
        b = await body(request)
        c = b.get("contract")
        contract_arg(c)
        try:
            dist = float(b.get("distance"))
        except (TypeError, ValueError):
            raise HTTPException(400, "distance must be a number")
        r = await request.app.state.guard.arm_trail(c, dist, origin="ui")
        return {"ok": r.ok, "trigger": r.trigger, "reason": r.reason}

    @app.post("/api/halt")
    async def api_halt(request: Request):
        await body(request)
        request.app.state.guard.trip_halt("manual")
        return {"halted": True}

    @app.post("/api/halt/clear")
    async def api_halt_clear(request: Request):
        """Human-only. There is deliberately no MCP equivalent."""
        await body(request)
        request.app.state.guard.clear_halt()
        return {"halted": request.app.state.guard.halted()}

    @app.post("/api/reconcile")
    async def api_reconcile(request: Request):
        await body(request)
        return await request.app.state.guard.reconcile()

    @app.post("/api/intent/resolve")
    async def api_intent_resolve(request: Request):
        """Human-only. Closes intents that reconcile could not find at the broker, so the desk is not stuck forever
        after a send that never landed. No MCP equivalent."""
        await body(request)
        n = request.app.state.guard.resolve_not_found()
        return {"resolved": n, "unreconciled": request.app.state.guard.unreconciled()}

    # ---- Robinhood orders (phase 1): the same gate as every POST, fixed codes only. Present only when the runtime and its guard
    # exist (PX_RH on) and never in a recorder. `release` and `halt/resolve` are human-only: no MCP tool, no chat path. ----
    if not rec and (rh is not None or (connect and px_rh.enabled(os.environ))):
        def _rh_guard(request: Request):
            g = getattr(request.app.state, "rh_guard", None)
            if g is None:
                raise HTTPException(503, "robinhood off")
            return g

        async def _rh_do(request: Request, fn):
            """Run a guard call; a Refused becomes {ok: false, code}: the code only, never the detail."""
            try:
                out = await fn(_rh_guard(request))
            except RhRefused as e:
                return {"ok": False, "code": e.code}
            return {"ok": True, **out}

        @app.post("/api/rh/preview")
        async def rh_preview(request: Request):
            b = await body(request)
            return await _rh_do(request, lambda g: _rh_preview(g, b))

        async def _rh_preview(g, b):
            return {"ticket": (await g.preview(b)).view()}

        @app.post("/api/rh/place")
        async def rh_place(request: Request):
            b = await body(request)
            h = b.get("confirm_hash")
            if not isinstance(h, str):                    # the hash is the trader's echo of what they saw: it is not optional
                return {"ok": False, "code": "hash_mismatch"}
            return await _rh_do(request, lambda g: g.place(b.get("ticket_id"), confirm_hash=h))

        @app.post("/api/rh/cancel")
        async def rh_cancel(request: Request):
            b = await body(request)
            return await _rh_do(request, lambda g: g.cancel(b.get("ticket_id")))

        @app.post("/api/rh/release")
        async def rh_release(request: Request):
            """Human-only. Frees a ticket whose order and approval vanished at the broker. No MCP equivalent."""
            b = await body(request)
            return await _rh_do(request, lambda g: g.release(b.get("ticket_id")))

        @app.post("/api/rh/discard")
        async def rh_discard(request: Request):
            """Drop an unplaced preview so its symbol frees up. Nothing is sent to Robinhood; a placed ticket is never touched."""
            b = await body(request)
            tid = b.get("ticket_id")
            return {"ok": True, "discarded": bool(_rh_guard(request).discard(tid)) if isinstance(tid, str) else False}

        @app.post("/api/rh/reconcile")
        async def rh_reconcile(request: Request):
            """Look an UNKNOWN ticket up at Robinhood by its ref_id. Never resends, never clears the halt."""
            b = await body(request)
            return await _rh_do(request, lambda g: g.reconcile(b.get("ticket_id")))

        @app.post("/api/rh/halt/resolve")
        async def rh_halt_resolve(request: Request):
            """Human-only, like /api/halt/clear. There is deliberately no MCP equivalent."""
            await body(request)
            g = _rh_guard(request)
            g.clear_halt()
            return {"ok": True, "halted": g.halted()}

        @app.get("/api/rh/tickets")
        async def rh_tickets(request: Request, stream: int = 0):
            r = getattr(request.app.state, "rh", None)
            return {"enabled": False} if r is None else {"enabled": True, **r.state.guard_view(bool(stream))}

    # ---- Robinhood LETF desk (display only): the vendored fund list, bars and quotes. GET only, market data with no account, and
    # only symbols the vendored universe names. Same presence rule as the order routes (PX_RH on, never a recorder). Every refusal
    # is {ok: false, code}: a fixed word, never provider text. No MCP tool, chat or digest path reaches these. ----
    if not rec and (rh is not None or (connect and px_rh.enabled(os.environ))):
        def _letf_universe(request: Request):
            st = request.app.state
            if getattr(st, "rh_letf", None) is None:
                st.rh_letf = px_letf.load() or False          # False: loaded and unusable, do not re-read the file every request
            return st.rh_letf or None

        def _letf_cache(request: Request):
            st = request.app.state
            if getattr(st, "rh_market", None) is None:
                st.rh_market = px_letf.MarketCache()
            return st.rh_market

        @app.get("/api/rh/letf")
        async def rh_letf(request: Request):
            if getattr(request.app.state, "rh", None) is None:
                return {"enabled": False}
            uni = _letf_universe(request)
            if uni is None:
                return {"enabled": True, **px_letf.fail("letf_unavailable")}
            return {"enabled": True, **uni.public_view()}

        @app.get("/api/rh/bars")
        async def rh_bars(request: Request, symbols: str = "", tf: str = ""):
            r = getattr(request.app.state, "rh", None)
            if r is None:
                return {"enabled": False}
            uni = _letf_universe(request)
            if uni is None:
                return px_letf.fail("letf_unavailable")
            return await px_letf.bars_response(r.reader, uni, _letf_cache(request), symbols, tf, r.can_read())

        @app.get("/api/rh/quotes")
        async def rh_quotes(request: Request, symbols: str = ""):
            r = getattr(request.app.state, "rh", None)
            if r is None:
                return {"enabled": False}
            uni = _letf_universe(request)
            if uni is None:
                return px_letf.fail("letf_unavailable")
            return await px_letf.quotes_response(r.reader, uni, _letf_cache(request), symbols, r.can_read())

        @app.get("/api/rh/movers")
        async def rh_movers(request: Request):
            r = getattr(request.app.state, "rh", None)
            if r is None:
                return {"enabled": False}
            uni = _letf_universe(request)
            if uni is None:
                return px_letf.fail("letf_unavailable")
            return await px_letf.movers_response(r.reader, uni, _letf_cache(request), r.can_read())

        @app.get("/api/rh/gex")
        async def rh_gex(request: Request, symbol: str = ""):
            """Dealer-gamma levels in the underlying's own price space (QQQ levels are QQQ prices). Needs PX_GEX_KEY; without one
            the answer is {ok: false, code: gex_off}. Display only."""
            if getattr(request.app.state, "rh", None) is None:
                return {"enabled": False}
            uni = _letf_universe(request)
            if uni is None:
                return px_letf.fail("letf_unavailable")
            st = request.app.state
            if getattr(st, "rh_letf_gex", None) is None:
                st.rh_letf_gex = {}
            return await px_letf_gex.levels(st.rh_letf_gex, uni, symbol)

    # ---- phone alerts (Web Push): full desk only. The service worker, the key, and a handful of CSRF-gated POSTs ----

    @app.get("/sw.js")
    async def service_worker():
        """Served from the root so its scope can be `/`. no-cache: a stale worker on a trading desk is a hazard. The worker itself
        caches nothing and intercepts no fetch."""
        return FileResponse(HERE / "static" / "sw.js", media_type="text/javascript",
                            headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})

    def pusher_of(a):
        p = getattr(a.state, "pusher", None)
        if p is None and not px_push.AVAILABLE:
            raise HTTPException(503, "alerts unavailable: the cryptography package is missing")
        if p is None:
            p = a.state.pusher = px_push.Pusher.from_env(ROOT)
        return p

    def push_view(p, sid):
        s = p.store.subs.get(sid) if isinstance(sid, str) else None
        prefs = s["prefs"] if s else px_push.clean_prefs({})
        return {"id": sid if s else None, "enabled": s is not None, "events": prefs["events"], "quiet": prefs["quiet"],
                "kinds": list(px_push.EVENT_KINDS)}

    @app.get("/api/push/vapid")
    async def push_vapid(request: Request):
        return {"key": pusher_of(request.app).vapid.public_b64}

    @app.get("/api/push/state")
    async def push_state(request: Request, id: str = Query("", max_length=16)):
        return push_view(pusher_of(request.app), id)

    @app.post("/api/push/subscribe")
    async def push_subscribe(request: Request):
        b = await body(request)
        p = pusher_of(request.app)
        sub = px_push.clean_subscription(b.get("subscription"), px_push.extra_suffixes())
        if sub is None:
            raise HTTPException(400, "bad subscription")
        try:
            sid = p.store.add(sub, b)
        except ValueError:
            raise HTTPException(409, "too many devices")
        return push_view(p, sid)

    @app.post("/api/push/prefs")
    async def push_prefs(request: Request):
        b = await body(request)
        p = pusher_of(request.app)
        if p.store.prefs(str(b.get("id", "")), b) is None:
            raise HTTPException(404, "not subscribed")
        return push_view(p, str(b["id"]))

    @app.post("/api/push/unsubscribe")
    async def push_unsubscribe(request: Request):
        b = await body(request)
        pusher_of(request.app).store.remove(str(b.get("id", "")))
        return {"enabled": False}

    @app.post("/api/push/test")
    async def push_test(request: Request):
        b = await body(request)
        p = pusher_of(request.app)
        sid = str(b.get("id", ""))
        if sid not in p.store.subs:
            raise HTTPException(404, "not subscribed")
        now = time.monotonic()
        if now - getattr(request.app.state, "push_test_at", -99.0) < 3.0:
            raise HTTPException(429, "slow down")
        request.app.state.push_test_at = now
        res = await p.send_to(sid, {"title": px_notify.TITLE, "body": "Test notification", "tag": "test", "kind": "test"})
        return {"result": res}

    # ---- desk chat: a relay to the read-only desk agent (chat.py). Full desk only, same POST gate, no path to the guard ----

    def chat_of(a):
        c = getattr(a.state, "chat", None)
        if c is None:
            c = a.state.chat = px_chat.Chat(px_chat.config())
        return c

    @app.get("/api/chat/state")
    async def chat_state(request: Request):
        return {"enabled": chat_of(request.app).enabled}

    @app.get("/api/llm/detect")
    async def llm_detect():
        """Read-only: which AI providers this computer can use (installed CLIs by NAME, local runtimes, hosted cards). Runs nothing, no keys."""
        gate = px_llm.Gate(experimental=_truthy(os.environ.get("PX_LLM_EXPERIMENTAL")))
        return await asyncio.to_thread(px_llm.detect, None, gate)

    @app.post("/api/chat")
    async def chat_ask(request: Request):
        try:
            if int(request.headers.get("content-length") or 0) > px_chat.MAX_BODY:
                raise HTTPException(413, "too big")
        except ValueError:
            raise HTTPException(400, "bad length")
        b = await body(request)
        if isinstance(b.get("prompt"), str) and re.search(r"\btrail", b["prompt"], re.I) and getattr(request.app.state, "guard", None):
            request.app.state.guard.open_trail_window()           # the trader typed a trail request: the agent may arm one for the next 2 minutes
        digest = None
        if px_llm_cfg.route() in ("http", "cli_brain"):
            # the digest goes to a third-party provider here, so build it in stream mode (the same trimmed view the stream-safe page shows)
            try:
                digest = px_digest.format_digest(await _ai(request, None, "long", px_digest.DEFAULT_RISK_PCT, 1.5, 1))
            except Exception:
                digest = None
        try:
            return await chat_of(request.app).ask_full(b.get("prompt"), b.get("images"), digest)
        except px_chat.ChatError as e:
            raise HTTPException(e.status, e.code)

    @app.post("/api/ag-ui")
    async def ag_ui_run(request: Request):
        """The Ask box as an AG-UI event stream (text subset, agui.py). Same gate, same prompt rules, same busy/429 as /api/chat."""
        try:
            if int(request.headers.get("content-length") or 0) > px_agui.MAX_BODY:
                raise HTTPException(413, "too big")
        except ValueError:
            raise HTTPException(400, "bad length")
        b = await body(request)
        try:
            run = px_agui.parse_run_input(b)
        except px_agui.AguiError as e:
            raise HTTPException(e.status, e.code)
        digest = None
        if px_llm_cfg.route() in ("http", "cli_brain"):
            try:
                digest = px_digest.format_digest(await _ai(request, None, "long", px_digest.DEFAULT_RISK_PCT, 1.5, 1))
            except Exception:
                digest = None
        try:
            res = await chat_of(request.app).ask_full(run["prompt"], None, digest)
            events = px_agui.run_events(run["threadId"], run["runId"], res)
        except px_chat.ChatError as e:
            if e.status == 429:
                raise HTTPException(429, e.code)
            events = px_agui.error_events(run["threadId"], run["runId"], e.code)

        async def gen():
            for ev in events:
                yield px_agui.sse(ev)
        return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    # ---- Ask box provider: choice, test, OpenRouter sign-in. The key is never returned by any of these ----

    def llm_login_of(a):
        o = getattr(a.state, "or_login", None)
        if o is None:
            o = a.state.or_login = px_llm_login.OrLogin()
        return o

    @app.get("/api/llm/config")
    async def llm_cfg_get():
        return px_llm_cfg.view()

    @app.post("/api/llm/config")
    async def llm_cfg_set(request: Request):
        b = await body(request)
        try:
            return px_llm_cfg.save(b)
        except px_llm_cfg.ConfigError as e:
            if e.code == "price_unknown":
                px_llm_prices.refresh_in_background()      # a daemon thread: this handler never waits on the network
            raise HTTPException(400, e.code)

    @app.post("/api/llm/clear")
    async def llm_cfg_clear(request: Request):
        await body(request)
        px_llm_cfg.clear()
        return px_llm_cfg.view()

    @app.post("/api/llm/test")
    async def llm_test(request: Request):
        await body(request)
        cfg = px_llm_cfg.resolve()
        if cfg is None:
            return {"ok": False, "code": "not_configured"}
        return await px_llm_chat.test(cfg)

    @app.post("/api/llm/login/start")
    async def llm_login_start(request: Request):
        await body(request)
        px_llm_prices.refresh_in_background()              # the minted key is saved under the ceiling: have the prices by then
        try:
            return await llm_login_of(request.app).start()
        except px_llm_login.LoginError as e:
            raise HTTPException(429 if e.code == "rate_limited" else 502, e.code)

    @app.get("/api/llm/login/status")
    async def llm_login_status(request: Request, pending_id: str = ""):
        return {"status": llm_login_of(request.app).status(pending_id)}

    # ---- thesis card (thesis.py): the trader's stated idea and plain-number checks. Full desk only, same POST gate, no path to the guard ----

    def thesis_of(a):
        t = getattr(a.state, "thesis", None)
        if t is None:
            t = a.state.thesis = px_thesis.Store(px_thesis.store_path(ROOT))
        return t

    def thesis_view(a, th):
        if th is None:
            return {"thesis": None, "checks": None, "facts": []}
        live = a.state.live
        last = (live.quotes.get(th["contract"]) or {}).get("lastPrice")
        stop = None
        for p in list(live.positions.values()):
            if p.get("contractId") != th["contract"]:
                continue
            side = {1: "long", 2: "short"}.get(p.get("type"))
            for o in list(live.orders.values()):
                if is_protective_stop(o, side, p.get("size"), th["contract"]) and isinstance(o.get("stopPrice"), (int, float)):
                    stop = o["stopPrice"]
                    break
        chk = px_thesis.check(th, last, stop, int(time.time() * 1000))
        return {"thesis": th, "checks": chk, "facts": px_thesis.facts(th, chk)}

    @app.get("/api/thesis")
    async def thesis_get(request: Request, contract: str = Query("", max_length=60)):
        if not px_thesis.CONTRACT.match(contract):
            raise HTTPException(400, "bad contract")
        a = request.app
        return {**thesis_view(a, thesis_of(a).latest(contract)), "types": list(px_thesis.TYPES), "presets": px_thesis.PRESETS}

    @app.post("/api/thesis")
    async def thesis_post(request: Request):
        b = await body(request)
        row = px_thesis.clean(b)
        if row is None:
            raise HTTPException(400, "bad thesis")
        a = request.app
        thesis_of(a).add(row)
        return thesis_view(a, row)

    mimetypes.add_type("text/javascript", ".js")   # Windows reads the registry, which can say text/plain
    mimetypes.add_type("application/manifest+json", ".webmanifest")
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    return app


def _push_extras(app):
    """Read-only facts the state dict does not carry: the guard's protection report, the drawdown limit, the fills, the working orders."""
    g, live = app.state.guard, app.state.live
    return {"protection": dict(g.protection or {}), "dd_limit": g.limits.dd_buffer,
            "trades": list(live.trades), "orders": dict(live.orders)}


def _push_contract(app):
    live = app.state.live
    for p in live.positions.values():
        if px_notify.root_of(p.get("contractId")):
            return p["contractId"]
    tape = live.tape_contracts()
    return tape[0] if tape else None


async def _notify_task(app):
    """Start the notifier: poll the same state dict /ai/state serves and push the differences. Never raises into the desk."""
    try:
        if not px_push.AVAILABLE:
            print("alerts off: the cryptography package is not installed", flush=True)
            return
        amounts, grace, interval = px_notify.config()
        if getattr(app.state, "pusher", None) is None:
            app.state.pusher = px_push.Pusher.from_env(ROOT)
        n = px_notify.Notifier(app.state.pusher, lambda c: px_digest.build_ai_state(app, c, with_pub=False), lambda: _push_extras(app),
                               lambda: _push_contract(app), amounts=amounts, grace_s=grace)
        app.state.notifier = n
        await px_notify.notify_loop(n, interval)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        print(f"notify disabled: {type(e).__name__}", flush=True)


SAFE_NAME = re.compile(r"^[A-Z0-9]{2,12}$")
SAFE_TEXT = re.compile(r"^[A-Za-z0-9 &./()\-]{1,60}$")


def _safe_name(v, contract_id):
    """A contract name like MESZ6 passes; anything else falls back to the root and expiry parsed from the id."""
    if isinstance(v, str) and SAFE_NAME.match(v):
        return v
    parts = str(contract_id).split(".")
    return "".join(parts[-2:]) if len(parts) >= 2 else "NA"


def _safe_text(v, fallback):
    """Gateway free text may only pass if it is short and punctuation-light; else use the fallback."""
    return v if isinstance(v, str) and SAFE_TEXT.match(v) else fallback


def _boot_code(e):
    """Fixed codes only: gateway error text never reaches the page or an AI reader."""
    if isinstance(e, PXNotConfigured):
        return "NOT_CONFIGURED"
    if isinstance(e, PXAuthError):
        return "AUTH_FAILED"
    if isinstance(e, PXRateLimited):
        return "RATE_LIMITED"
    if isinstance(e, PXError) and "no tradable account" in str(e):
        return "NO_ACCOUNT"
    return "UPSTREAM_ERROR"


async def _snapshot(app):
    """Read positions, orders and today's fills from REST and apply them without clobbering
    anything a live event changed while the reads were in flight."""
    c, live = app.state.client, app.state.live
    live.begin_seed()
    try:
        positions = await c.open_positions(live.account_id)
        orders = await c.open_orders(live.account_id)
        trades = await c.trades(live.account_id, session_start().isoformat(), datetime.now(timezone.utc).isoformat())
    except BaseException:
        live._touched = None
        raise
    live.seed(positions, orders)
    live.seed_trades(trades)
    guard = getattr(app.state, "guard", None)
    if guard is not None:       # a REST seed raises no position event: make sure nothing it found is naked
        try:
            await guard.protect_open_positions()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - recovery must never break the reseed
            print(f"protect failed: {type(e).__name__}", flush=True)


def _quiet(app):
    """Market closed (Fri 16:05 to Sun 16:55 CT) AND the desk knows it is flat: background API traffic pauses. Anything that is
    not provably flat (unseeded positions, a position, a working order) keeps every loop running. PX_WEEKEND_QUIET=0 turns it off."""
    if (os.getenv("PX_WEEKEND_QUIET") or "1").strip() == "0":
        return False
    live = getattr(app.state, "live", None)
    if live is None or not getattr(live, "positions_seeded", False) or getattr(live, "positions", True) or getattr(live, "orders", True):
        return False       # anything unknown counts as not flat
    return px_tradeday.market_quiet()


async def _boot(app):
    """Pick the account, seed from REST, then start the user hub."""
    c, live, user = app.state.client, app.state.live, app.state.user
    accts = await c.accounts(True)
    want = os.getenv("PX_ACCOUNT_ID")
    acct = next((a for a in accts if str(a["id"]) == want), None) if want else \
        next((a for a in accts if a.get("canTrade")), None)
    if acct is None:
        raise PXError("no tradable account found (set PX_ACCOUNT_ID)")
    bound = getattr(getattr(app.state, "guard", None), "limits", None)
    if bound is not None and not want:
        # Opens already refuse without a bound account, but flatten, the watchdog and PX_FLAT_BY act on whatever account is
        # selected: never let them run on an arbitrary one.
        raise PXError("PX_ACCOUNT_ID is not set: refusing to act on an arbitrary account")
    live.select_account(acct["id"])
    live.account = acct
    await user.subscribe("SubscribeAccounts", unsub_target="UnsubscribeAccounts")
    for t in ("Orders", "Positions", "Trades"):
        await user.subscribe(f"Subscribe{t}", acct["id"], unsub_target=f"Unsubscribe{t}")
    user.start()
    if not getattr(app.state, "reseed_listening", False):          # once, and BEFORE the snapshot: a failed first snapshot must still reseed on a resync
        app.state.reseed_listening = True
        user.listen(lambda kind: _schedule_reseed(app) if kind == "resync" else None)   # any user-hub reconnect may have missed events
    await _snapshot(app)


async def _boot_retry(app):
    """The first boot can fail (network not up when the service starts, a login hiccup). Keep trying on a backoff until it works."""
    delay = 5.0
    while app.state.boot_error:
        await asyncio.sleep(delay)
        delay = min(delay * 2, 60.0)
        if _quiet(app):
            continue
        try:
            await _boot(app)
            app.state.boot_error = None
            print("boot recovered", flush=True)
        except (PXError, KeyError, IndexError) as e:
            app.state.boot_error = _boot_code(e)


def _deadline_age(app):
    """Seconds since the deadline loop last started an iteration; None before the first tick and where the task does not exist."""
    t = getattr(app.state, "loop_tick", None)
    return None if t is None else round(max(0.0, time.monotonic() - t), 1)


async def _deadline_loop(app):
    """Once a second: at PX_FLAT_BY, flatten. A failed flatten halts and is retried every 5 seconds while exposure remains."""
    while True:
        app.state.loop_tick = time.monotonic()      # heartbeat for /state.json loops.deadline_age_s; a slow broker call below can legitimately make it 5 s+ stale
        try:
            await asyncio.sleep(1.0)
            g = getattr(app.state, "guard", None)
            r = await g.enforce_flat_by() if g is not None else None
            if g is not None:
                await g.expire_resting_entries()          # a limit entry that rested past PX_LIMIT_TTL_S is cancelled (sim, reduce-only)
            if r is not None and not r.flat:
                await asyncio.sleep(4.0)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - the loop must survive anything
            print(f"deadline loop: {type(e).__name__}", flush=True)


async def _rh_track_loop(app, sleep=asyncio.sleep):
    """Once a second: let the Robinhood guard poll its approvals (`Guard.track` keeps its own 15 s cadence and backoff). Read-only.
    An unexpected error here doubles an extra pause (2 s up to 60 s) so a broken loop cannot spin; it never ends the loop."""
    pause = 0
    while True:
        try:
            await sleep(1.0 + pause)
            g = getattr(app.state, "rh_guard", None)
            if g is not None:
                await g.track()
            pause = 0
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - the loop must survive anything
            pause = min(max(pause * 2, 2), 60)
            print(f"rh track loop: {type(e).__name__}", flush=True)


async def _indicators_eval(app, cid, tf, res=None):
    """indicators.evaluate for one (contract, timeframe) from the cached respect scan and the bars it already fetched.
    None while the data is not there yet. Raises RespectError with a fixed code."""
    res = res if res is not None else await px_digest.respect_result(app, cid)
    d = ((res or {}).get("tfs") or {}).get(tf)
    hit = getattr(app.state, "respect_bars", {}).get((cid, tf))
    if not isinstance(d, dict) or not hit or d.get("note"):
        return None
    bars = px_respect.normalize(hit["bars"])
    if not bars:
        return None
    return px_ind.evaluate(d, bars)


TRACK_MIN_S = 60.0


def _track_interval():
    try:
        return max(TRACK_MIN_S, float(os.getenv("PX_TRACK_INTERVAL_S", 300)))
    except ValueError:
        return 300.0


async def _resolve_roots(app, roots, have):
    """Front contract id per root, added to `have` (root -> id). Unknown roots are skipped with a key-name-only warning."""
    now = datetime.now(timezone.utc)
    for root in roots:
        if root in have:
            continue
        try:
            cs = await app.state.client.search_contracts(root, live=_live_data())
        except PXError:
            raise
        cid = px_ind.front_contract(cs, root, now.year, now.month)
        if cid is None:
            print(f"track: no contract found for root {root}", flush=True)
            have[root] = None            # remembered so an unknown root is not searched every cycle
            continue
        have[root] = cid


def _regime_fields(app, cid, ind):
    """Chop and late-in-the-move measures for the bias log, so the grade can later be scored by regime. Numbers only; None when unknown."""
    r5, htf = ind.get("reg5") or {}, px_digest.htf_regime(app, cid)
    return {"er5": r5.get("er"), "vwapx": r5.get("vwapx"), "run_up": r5.get("run_up"), "run_dn": r5.get("run_dn"),
            "adx15": htf["15m"]["adx"], "er15": htf["15m"]["er"], "adx1h": htf["1h"]["adx"], "er1h": htf["1h"]["er"]}


BIAS_BAR_MAX_AGE_MS = 3 * 300_000      # the bar the loop logs closed seconds ago; three bars tolerates a slow bars API, not a weekend


def bias_bar_is_stale(closed_ts, now_ms):
    try:
        return now_ms - float(closed_ts) > BIAS_BAR_MAX_AGE_MS
    except (TypeError, ValueError):
        return True


async def _bias_snapshot(app, cid):
    """One BIAS log line for later grading, keyed to the last CLOSED 5m bar: the read is computed at that bar's close price and the line
    carries the inputs and the rule version, so it can be rebuilt and scored against what price did next. Numbers and enums only.
    The still-forming bar can touch ATR, EMA and VWAP by one print; closed_close, not the live quote, is the price of record.
    None when there is no usable indicator set, closed bar or bias."""
    ind = await px_digest.indicators(app, cid)
    if not ind or ind.get("closed_ts") is None or ind.get("closed_close") is None:
        return None
    if bias_bar_is_stale(ind["closed_ts"], time.time() * 1000):     # after a closure the last closed bar is days old: never file today's inputs under it
        return None
    live = app.state.live
    ind = {**ind, **(ind.get("closed") or {})}                          # every input from CLOSED bars: nothing of the next bar leaks into the bar being logged
    em = ind.get("ema") or {}
    b = px_digest.bias_state(app, cid, ind, ind["closed_close"], px_flow.summary(live.flow, cid, time.time() * 1000))
    return {"ts": int(time.time() * 1000), "contract": cid, "tf": "bias", "bar_ts": int(ind["closed_ts"]), "price": ind["closed_close"],
            "atr": ind.get("atr"), "adx": ind.get("adx"), "atr_pctile": ind.get("atr_pctile"), "rsi": ind.get("rsi"), "vwap": ind.get("vwap"),
            "ema21": em.get("21"), "s21": em.get("slope21"), "rule": b.get("rule"), "direction": b["direction"], "grade": b["grade"], "score": b["score"], "max": b.get("max"),
            "agree": b["agree"], "reads": b["reads"], "entry": b.get("entry"), "votes": b["votes"], "flags": b["flags"],
            **_regime_fields(app, cid, ind)}


async def _bias_log_loop(app):
    """Append one bias line per tracked contract just after every 5 minute bar closes (the log dedupes on the closed bar's timestamp)."""
    biaslog = px_grades.GradeLog(os.getenv("PX_BIAS_LOG_FILE") or (pathlib.Path(ROOT) / "data" / "bias_log.jsonl"))
    while True:
        now = time.time()
        await asyncio.sleep(300 - (now % 300) + 8)          # eight seconds past the boundary: the closed bar is in the history by then
        if _quiet(app):
            continue
        for root, cid in list((getattr(app.state, "tracked", None) or {}).items()):
            if not cid:
                continue
            try:
                px_digest.invalidate_indicators(app, cid)        # a fresh read at the boundary, not a 15 s old cache
                entry = await _bias_snapshot(app, cid)
                if entry:
                    biaslog.log(entry)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - logging must never break the desk
                print(f"bias log failed {root} {type(e).__name__}", flush=True)
            await asyncio.sleep(1.0)


def journal_tick(app, ledger):
    """Move any new fills from live state into the ledger and rebuild the trade memory when something was added. In memory plus one
    small file write, so it is safe to run on any cadence. Returns the number of new fills."""
    new = ledger.add(px_journal.fill_rows(app.state.live.trades))
    if new:
        px_journal.write_memory(ROOT, ledger_path=ledger.path)
    return len(new)


async def _journal_loop(app):
    """The trader's trade memory (journal.py): every fill the desk sees goes to data/trades.jsonl, and data/memory/trades.md is rebuilt.
    One REST read of the last 30 days once the first seed has landed, so history older than this desk's own session is not lost. Read-only."""
    ledger = px_journal.Ledger(os.getenv("PX_JOURNAL_FILE") or (pathlib.Path(ROOT) / "data" / "trades.jsonl"))
    live, backfilled = app.state.live, False
    while True:
        try:
            if live.trades_seeded:
                if not backfilled and not _quiet(app):
                    backfilled = True                                  # one attempt per boot: a failure is logged, never hammered
                    end = datetime.now(timezone.utc)
                    old = await app.state.client.trades(live.account_id, (end - timedelta(days=30)).isoformat(), end.isoformat())
                    if ledger.add(px_journal.fill_rows(old)):
                        px_journal.write_memory(ROOT, ledger_path=ledger.path)
                journal_tick(app, ledger)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - the journal must never break the desk
            print(f"journal failed {type(e).__name__}", flush=True)
        await asyncio.sleep(15)


async def _tomorrow_ledger_loop(app):
    """Record tonight's Tomorrow's Map for each tracked contract after the cash close, and grade finished sessions. Reads and a local file only."""
    path = px_tledger.path_from_env(ROOT)
    while True:
        now = time.time()
        await asyncio.sleep(300 - (now % 300) + 20)
        if _quiet(app):
            continue
        try:
            await px_tledger.tick(app, path, time.time())
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - the record must never break the desk
            print(f"tomorrow ledger failed {type(e).__name__}", flush=True)


async def _mapplan_shadow_loop(app):
    """SHADOW MODE (Round 21): at each 5m close, grade earlier dealer-map proposals and file new ones. Logs only: nothing is shown or stageable."""
    path = px_mapplan.path_from_env(ROOT)
    print("mapplan shadow loop started (logs only; nothing is shown or stageable)", flush=True)
    while True:
        now = time.time()
        await asyncio.sleep(300 - (now % 300) + 25)                  # after the bias log (+8 s), so the closed bar is in the cached history
        if _quiet(app):
            continue
        try:
            await px_mapplan.tick(app, path, time.time())
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - the record must never break the desk
            print(f"mapplan shadow failed {type(e).__name__}", flush=True)


async def _track_loop(app, roots):
    """Desk-side tracking, no browser needed: keep the trade tape on for the front contract of each root, rescan the
    respect set every PX_TRACK_INTERVAL_S (sequentially: retrieveBars has a budget), and append the grade log."""
    grade = px_grades.GradeLog.from_env(ROOT)
    app.state.grades = grade
    have, taped, delay = {}, set(), 5.0
    while app.state.boot_error:                       # hubs are not up until the boot succeeded
        await asyncio.sleep(2.0)
    while True:
        try:
            await _resolve_roots(app, roots, have)
            app.state.tracked = have
            for cid in [c for c in have.values() if c and c not in taped]:
                await app.state.live._ensure_tape(cid)
                taped.add(cid)
            if app.state.market is not None and taped:
                app.state.market.start()
            break
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - retry with backoff
            print(f"track: boot failed ({type(e).__name__}), retrying", flush=True)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 120.0)
    interval = _track_interval()
    while True:
        if _quiet(app):                                   # market closed and flat: no rescan, no bars budget spent
            await asyncio.sleep(60.0)
            continue
        for root in roots:
            cid = have.get(root)
            if not cid:
                continue
            try:
                res = await px_digest.respect_result(app, cid)
                for tf in px_respect.TIMEFRAMES:
                    ev = await _indicators_eval(app, cid, tf, res)
                    if ev is not None:
                        grade.log_eval(cid, tf, ev)
            except asyncio.CancelledError:
                raise
            except px_digest.RespectError as e:
                print(f"track: scan failed {root} {e.code}", flush=True)
            except Exception as e:  # noqa: BLE001 - one contract never stops the loop
                print(f"track: scan failed {root} {type(e).__name__}", flush=True)
            await asyncio.sleep(1.0)
        await asyncio.sleep(interval)


LOGOUT_RECONNECT_COOLDOWN_S = 300.0


def _on_gateway_logout(app):
    """"Multiple sessions detected": halt, and stop trusting the cache. The gateway keeps the socket open but stops pushing, so no
    resync ever follows by itself (2026-10-30: a position and its stop were invisible for a day). Mark unseeded, force the user hub to
    reconnect (subscriptions replay, resync fires) and re-read from REST now, halted or not: the reseed is read-only."""
    app.state.guard.trip_halt("gateway_logout")
    app.state.live.mark_unseeded()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    hub = getattr(app.state, "user", None)
    now = time.monotonic()
    last = getattr(app.state, "logout_reconnect_at", None)
    if hub is not None and (last is None or now - last >= LOGOUT_RECONNECT_COOLDOWN_S):
        # At most one forced reconnect per window: "multiple sessions" means another session holds the login, and if it is still
        # alive our reconnect can trigger another logout, forever. The halt, the unseed and the REST reseed above/below always run.
        app.state.logout_reconnect_at = now
        app.state.logout_reconnect_task = loop.create_task(hub.reconnect())
    _schedule_reseed(app)


def _reseed_interval():
    try:
        v = float((os.getenv("PX_RESEED_S") or "60").strip())
    except ValueError:
        return 60.0
    return 60.0 if v != v or v < 0 else v        # blank or garbled falls back; 0 turns the loop off


async def _reseed_tick(app):
    """One REST re-read of positions, orders and fills. A failure marks the state UNSEEDED (unknown, never flat). True if it landed."""
    try:
        await _snapshot(app)
        return True
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 - any failure means the cache is unverified
        app.state.live.mark_unseeded()
        print(f"periodic reseed failed: {type(e).__name__}", flush=True)
        return False


def tradewatch_tick(app, tw):
    """One look at the desk's own fills, positions and working orders. Read-only; returns the new events."""
    live = app.state.live
    return tw.step(list(live.trades), list(live.positions.values()), list(live.orders.values()),
                   bool(live.trades_seeded and live.positions_seeded), time.monotonic(), int(time.time() * 1000))


async def _tradewatch_loop(app):
    """Trade-event detector (tradewatch.py), default OFF (PX_TRADEWATCH=1). Display and digest only; no path to the guard."""
    _, nostop = px_tradewatch.config()
    bias_path = os.getenv("PX_BIAS_LOG_FILE") or (pathlib.Path(ROOT) / "data" / "bias_log.jsonl")
    tw = app.state.tradewatch = px_tradewatch.TradeWatch(nostop, lambda: px_journal.read_bias(bias_path))
    while True:
        try:
            tradewatch_tick(app, tw)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - the detector must never break the desk
            print(f"tradewatch failed {type(e).__name__}", flush=True)
        await asyncio.sleep(2)


async def _reseed_loop(app):
    """Belt and braces for a silently dead user stream (logout, a dropped subscription): re-read the broker every PX_RESEED_S
    (default 60, 0 off). Read-only; the snapshot keeps anything a live event touched mid-read and re-runs protect_open_positions."""
    while True:
        every = _reseed_interval()
        await asyncio.sleep(max(every, 5.0) if every else 60.0)
        if not _reseed_interval() or _quiet(app) or getattr(app.state, "boot_error", None) or app.state.live.account_id is None:
            continue
        t = getattr(app.state, "reseed_task", None)
        if t is None or t.done():
            await _reseed_tick(app)


def _schedule_reseed(app):
    t = getattr(app.state, "reseed_task", None)
    if t is None or t.done():
        app.state.reseed_task = asyncio.get_running_loop().create_task(_reseed(app))


async def _reseed(app):
    """Re-read after a resync. On failure, mark state UNSEEDED (so day P&L reads None and the
    guard refuses to open) and retry with backoff until it works; never carry on silently with stale state."""
    live = app.state.live
    delay = 1.0
    while True:
        try:
            await _snapshot(app)
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - any failure must flag state as unseeded
            live.positions_seeded = live.trades_seeded = False
            print(f"reseed failed: {type(e).__name__}", flush=True)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15)


def main():
    import uvicorn
    from projectx_desk.env import load_env_file
    loaded = load_env_file()
    if loaded:
        print(f"loaded {len(loaded)} settings from .env.projectx (names only): {', '.join(sorted(loaded))}", flush=True)
    host = os.getenv("PX_HOST", "127.0.0.1")
    problem = (record_only_problem() if record_only_enabled() else None) or px_net.bind_problem(host, os.getenv("PX_OPERATOR_TOKEN"), os.getenv("PX_ALLOWED_HOSTS"), px_mcp.weak_token_reason, open_lan=px_net.open_lan_enabled())
    if problem:
        raise SystemExit(problem)
    if not px_net.is_loopback(host) and px_net.open_lan_enabled() and not os.getenv("PX_OPERATOR_TOKEN"):
        print(f"WARNING: bound to {host} with NO login (PX_OPEN_LAN=1). Anything that can reach this port can stage and place within your caps.", flush=True)
    elif not px_net.is_loopback(host):
        print(f"WARNING: bound to {host}. The operator login is HTTP Basic; without TLS in front it sends the token in the clear. "
              "Use Tailscale or a TLS reverse proxy (docs/DEPLOY.md).", flush=True)
    if "--init-data" in sys.argv[1:]:
        print(f"wrote {px_datacheck.init_data(ROOT)}", flush=True)
        raise SystemExit(0)
    refusal = px_datacheck.problem(os.environ, ROOT)      # before the lock: the lock would mkdir an unmounted data dir
    if refusal:
        raise SystemExit(refusal)
    _lock = px_lock.acquire()           # noqa: F841 - held for the life of the process
    uvicorn.run(create_app(), host=host, port=_port(), log_level="info", timeout_graceful_shutdown=5)   # open SSE tabs must not make a restart wait out the stop timeout and get SIGKILLed before the tape is saved


if __name__ == "__main__":
    main()
