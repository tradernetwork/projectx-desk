"""The model cannot reach an order: a static pin on the brain/LLM layer, in the style of tests/test_px_guard_pin.py (which stays the
authority on the order path itself and is not changed by this file).

What is pinned here:

1. IMPORTS. No brain module reaches the guard, the broker client, the hubs, the desk MCP server or the app, directly or through
   any chain of in-package imports (the whole import graph is built by AST, lazy function-level imports included).
2. NAMES. No brain module touches an attribute or name that stages, places, cancels, flattens or halts.
3. THE CHILD PROCESS. The CLI recipes are constants with every tool off and no MCP server, and the child's environment carries no
   `PX_*` variable, so a CLI used as the brain is not handed the desk MCP token or URL either.
4. PAYLOADS. Outside the two guard modules (and the server-side mocks), no file builds an order payload: no dict literal,
   `dict(...)` call, key assignment or `.update(...)` with the keys of a ProjectX or Robinhood order.

KNOWN LIMITS (what a static check cannot see; said plainly rather than implied away):

* a payload whose keys are computed at run time (a variable, `zip`, a comprehension over data, a JSON string parsed or formatted,
  a dict received from a file or the network and passed on);
* an import by a computed name (`importlib`, `__import__` and `sys.modules` are refused in the brain modules here and package-wide
  by the guard pin, but a C extension or `ctypes` is not modelled);
* what a brain CLI does INSIDE its own process. The recipe turns Claude's tools and MCP off and withholds the desk's environment;
  Hermes has no verified tool-off switch (it is experimental and gated for that reason). A CLI that ignores its flags, or a
  Hermes install the trader has separately attached to the desk MCP with its own token, is outside this test. Even then the desk
  MCP has no place, flatten, cancel or clear-halt tool (tests/test_px_guard_pin.py and the MCP tests pin that).
* a payload sent by hand through a module the guard pin already lists under its own KNOWN LIMITS (raw sockets and the like).
"""
import ast
import pathlib

import pytest

from test_px_guard_pin import GUARD_FILES, MONEY_ATTRS, PKG, SERVER_SIDE_MOCKS

ROOT = pathlib.Path(__file__).resolve().parent.parent

# The brain/LLM layer: everything between the Ask box route and a model.
BRAIN = ("llm_cli_brain", "llm_chat", "llm_config", "llm_providers", "llm_prices", "llm_login", "chat", "agui", "reply_guard")
# Modules a brain module must never reach, even transitively: the two order paths, the broker client and hubs (the bearer token
# and the wire), the desk's own MCP server (preview, halt, arm_trail), the Robinhood MCP client (holds the write capability),
# the app (owns the guard) and the mocks.
FORBIDDEN = {"guard", "rh.guard", "client", "hub", "mcp", "rh.mcp", "app", "dev_gateway", "dev_robinhood", "state", "limits", "sizing", "anchor"}
# Names that stage, send or stop something. `preview` and `halt` are legal for MCP; the brain may not even do those.
ORDER_NAMES = MONEY_ATTRS | {"preview", "halt", "submit", "readiness", "open_trail_window", "protect_open_positions",
                             "expire_resting_entries", "Guard", "PXClient", "mint_write_cap"}
DYNAMIC_ATTRS = {"import_module", "__import__", "modules"}                 # importlib.import_module, builtins.__import__, sys.modules
DYNAMIC_NAMES = {"importlib", "__import__", "import_module", "eval", "exec", "compile", "globals", "ctypes"}


def _module_name(path):
    rel = path.relative_to(ROOT / PKG).with_suffix("")
    parts = [p for p in rel.parts if p != "__init__"]
    return ".".join(parts)


def _package_modules():
    return {_module_name(f): f for f in sorted((ROOT / PKG).rglob("*.py"))}


def _imports(tree, mod, known):
    """In-package modules `mod` imports, as dotted names relative to the package. Handles `from . import x`, `from .x import y`,
    `from .. import x` inside a subpackage, `import projectx_desk.x` and `from projectx_desk import x` / `from projectx_desk.x import y`."""
    here = mod.split(".")[:-1] if mod else []
    out = set()

    def add(name):
        if name in known:
            out.add(name)
            return True
        return False
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.name == PKG or a.name.startswith(PKG + "."):
                    rest = a.name[len(PKG) + 1:]
                    while rest and not add(rest):
                        rest = rest.rpartition(".")[0]
        elif isinstance(n, ast.ImportFrom):
            if n.level:
                base = here[:len(here) - (n.level - 1)] if n.level > 1 else here
                if n.level - 1 > len(here):
                    continue
            elif n.module and (n.module == PKG or n.module.startswith(PKG + ".")):
                base = []
            else:
                continue
            modpath = base + ([p for p in n.module.split(".")] if n.module else [])
            if not n.level:
                modpath = modpath[1:]                                   # drop the package name itself
            stem = ".".join(modpath)
            if stem:
                add(stem)
            for a in n.names:                                           # `from . import guard` / `from .rh import guard`
                add(".".join(modpath + [a.name]))
    return out


def _graph():
    mods = _package_modules()
    return {m: _imports(ast.parse(f.read_text(encoding="utf-8")), m, mods) for m, f in mods.items()}


def _reach(graph, start):
    """{module: the import chain that reaches it} for everything `start` can import, transitively."""
    seen, todo = {start: [start]}, [start]
    while todo:
        m = todo.pop()
        for nxt in sorted(graph.get(m, ())):
            if nxt not in seen:
                seen[nxt] = seen[m] + [nxt]
                todo.append(nxt)
    return seen


# ---- 1. imports ----------------------------------------------------------------------------------------------------------------

def test_the_brain_modules_exist_and_the_forbidden_ones_are_real():
    mods = _package_modules()
    assert set(BRAIN) <= set(mods), sorted(set(BRAIN) - set(mods))
    assert FORBIDDEN <= set(mods), sorted(FORBIDDEN - set(mods))          # a renamed guard must not make this pin vacuous
    assert {f"{PKG}/{m.replace('.', '/')}.py" for m in ("guard", "rh.guard")} == set(GUARD_FILES)


def test_import_graph_sees_the_shapes_it_must():
    known = {"guard", "rh.guard", "rh.mcp", "chat", "rh.state", "llm_providers"}

    def imp(src, mod="chat"):
        return _imports(ast.parse(src), mod, known)
    assert imp("from . import guard") == {"guard"}
    assert imp("from .guard import Guard") == {"guard"}
    assert imp("from .rh import guard") == {"rh.guard"}
    assert imp("from .rh.guard import Guard as G") == {"rh.guard"}
    assert imp("import projectx_desk.guard") == {"guard"}
    assert imp("import projectx_desk.rh.guard as g") == {"rh.guard"}
    assert imp("from projectx_desk import guard") == {"guard"}
    assert imp("from projectx_desk.rh import mcp") == {"rh.mcp"}
    assert imp("def f():\n    from . import guard\n    return guard") == {"guard"}            # a lazy import still counts
    assert imp("from . import guard", "rh.state") == {"rh.guard"}                             # relative to the subpackage
    assert imp("from .. import guard", "rh.state") == {"guard"}
    assert imp("from ..guard import Guard", "rh.state") == {"guard"}
    assert imp("from . import llm_providers as lp\nimport json") == {"llm_providers"}
    assert imp("import guard\nfrom guard import x\nimport os") == set()                       # not this package's guard


@pytest.mark.parametrize("mod", BRAIN)
def test_no_brain_module_can_import_its_way_to_the_order_path(mod):
    reach = _reach(_graph(), mod)
    hit = {m: " -> ".join(chain) for m, chain in reach.items() if m in FORBIDDEN}
    assert not hit, f"{mod} reaches the order path: {hit}"


def test_the_reach_check_would_catch_a_transitive_import():
    g = {"llm_chat": {"redact"}, "redact": {"helper"}, "helper": {"guard"}, "guard": set()}
    assert _reach(g, "llm_chat")["guard"] == ["llm_chat", "redact", "helper", "guard"]
    assert "guard" in _reach(_graph(), "app")                                                 # the graph is not empty: app does own the guard


# ---- 2. names ------------------------------------------------------------------------------------------------------------------

def _name_violations(src, label):
    out = []
    for n in ast.walk(ast.parse(src)):
        if isinstance(n, ast.Attribute) and n.attr in ORDER_NAMES | DYNAMIC_ATTRS:
            out.append(f"{label}:{n.lineno} .{n.attr}")
        if isinstance(n, ast.Name) and n.id in ORDER_NAMES | DYNAMIC_NAMES:
            out.append(f"{label}:{n.lineno} {n.id}")
        if isinstance(n, ast.alias) and (n.name.split(".")[0] in DYNAMIC_NAMES or n.name in ORDER_NAMES):
            out.append(f"{label}:{getattr(n, 'lineno', 0)} imports {n.name}")
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("getattr", "setattr", "hasattr"):
            nm = n.args[1] if len(n.args) > 1 else None
            if not isinstance(nm, ast.Constant) or nm.value in ORDER_NAMES:
                out.append(f"{label}:{n.lineno} {n.func.id} by a computed or order name")
    return out


@pytest.mark.parametrize("mod", BRAIN)
def test_no_brain_module_names_an_order_action_or_a_dynamic_import(mod):
    src = (ROOT / PKG / (mod + ".py")).read_text(encoding="utf-8")
    assert _name_violations(src, mod) == []


def test_the_name_check_catches_what_it_should():
    for src in ("await guard.place(t, origin='ai', confirm_hash=h)", "g.preview(contract_id=c)", "g.halt('x')", "x = guard.flatten",
                "import importlib", "importlib.import_module('projectx_desk.guard')", "__import__('projectx_desk.guard')",
                "import sys\nsys.modules['projectx_desk.guard']", "getattr(g, name)()", "getattr(g, 'place')", "from .guard import Guard",
                "client.submit(tool, args)", "eval('1')", "request.app.state.guard.open_trail_window()"):
        assert _name_violations(src, "x"), src
    assert _name_violations("r = await llm_chat.ask(cfg, system, turns)\nd = getattr(a.state, 'chat', None)", "x") == []


def test_only_llm_providers_starts_a_process_in_the_brain_layer():
    for mod in BRAIN:
        tree = ast.parse((ROOT / PKG / (mod + ".py")).read_text(encoding="utf-8"))
        mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} \
            | {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        if mod != "llm_providers":
            assert "subprocess" not in mods and "pty" not in mods and "multiprocessing" not in mods, mod
            assert not attrs & {"Popen", "create_subprocess_exec", "create_subprocess_shell", "system", "popen", "execv", "spawnv", "fork"}, mod
        for n in ast.walk(tree):                                           # and nowhere is a shell asked for
            if isinstance(n, ast.keyword) and n.arg == "shell":
                assert isinstance(n.value, ast.Constant) and n.value.value is False, mod
            if isinstance(n, ast.Constant) and isinstance(n.value, str):
                assert n.value not in ("-lc", "-c", "/bin/sh", "/bin/bash", "sh", "bash", "cmd.exe", "$SHELL", "SHELL"), (mod, n.value)


# ---- 3. the child process ------------------------------------------------------------------------------------------------------

def test_cli_recipes_are_constants_with_tools_and_mcp_off_and_no_desk_environment():
    from projectx_desk import llm_cli_brain as brain
    assert set(brain.RECIPES) == {"claude_cli", "hermes_cli"}
    for r in brain.RECIPES.values():
        assert isinstance(r.args, tuple) and all(isinstance(a, str) for a in r.args)
        joined = " ".join(r.args).lower()
        for word in ("--mcp-config", "mcp__", "deskmcp", "--allowedtools", "bypasspermissions", "--dangerously", "--yolo", "/mcp", "127.0.0.1", "localhost"):
            assert word not in joined, (r.provider, word)
    c = brain.RECIPES["claude_cli"].args
    assert c[c.index("--tools") + 1] == "" and "--strict-mcp-config" in c and "--max-budget-usd" in c
    h = brain.RECIPES["hermes_cli"].args
    assert h[h.index("--max-turns") + 1] == "1"
    env = brain.child_env({"PATH": "/usr/bin", "HOME": "/home/x", "PX_MCP_TOKEN": "t", "PX_OPERATOR_TOKEN": "t", "PX_TRADING": "1",
                           "PX_LLM_KEY": "k", "OPENROUTER_API_KEY": "k", "ANTHROPIC_API_KEY": "k", "XDG_CONFIG_HOME": "/x", "SECRET": "s"})
    assert env == {"PATH": "/usr/bin", "HOME": "/home/x", "XDG_CONFIG_HOME": "/x"}
    assert not any(k.startswith("PX_") for k in brain.ENV_KEEP) and not any(p.startswith("PX") for p in brain.ENV_KEEP_PREFIX)


# ---- 4. order payloads -----------------------------------------------------------------------------------------------------------

# Keys that exist only on an order WRITE (never in a read request the desk sends).
PX_ORDER_ONLY = {"stopLossBracket", "takeProfitBracket", "linkedOrderId"}
# A ProjectX order body: the account, an instrument or an order to act on, and what to do with it.
PX_WHAT = {"size", "side", "type", "limitPrice", "stopPrice", "trailPrice", "customTag"}
# A Robinhood order tool's arguments: the account plus an order field.
RH_WHAT = {"quantity", "time_in_force", "ref_id", "order_id", "limit_price", "stop_price", "side", "type"}


def _payload_shape(keys):
    """Why a set of constant dict keys is an order payload, or None."""
    k = set(keys)
    if k & PX_ORDER_ONLY:
        return "bracket/link key " + ", ".join(sorted(k & PX_ORDER_ONLY))
    if "accountId" in k and "contractId" in k and k & PX_WHAT:
        return "ProjectX place shape"
    if "accountId" in k and "orderId" in k:
        return "ProjectX modify/cancel shape"
    if "accountId" in k and "contractId" in k and len(k) == 2:
        return "ProjectX close-position shape"
    if "account_number" in k and k & RH_WHAT:
        return "Robinhood order shape"
    return None


def payload_violations(source, filename):
    """Every place `source` builds a dict with the keys of an order. Per-scope: keys added to one name by `d[k] = v`,
    `d.update(k=v)`, `d.update({...})` or `d.setdefault(k, v)` are counted together with the literal that created it."""
    if filename in GUARD_FILES or filename in SERVER_SIDE_MOCKS:
        return []
    out, tree = [], ast.parse(source)
    scopes = [tree] + [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))]

    def const_keys(node):
        if isinstance(node, ast.Dict):
            return {k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
            keys = {k.arg for k in node.keywords if k.arg}
            for a in node.args:
                keys |= const_keys(a)
            return keys
        return set()

    for n in ast.walk(tree):
        if isinstance(n, (ast.Dict, ast.Call)):
            why = _payload_shape(const_keys(n))
            if why:
                out.append(f"{filename}:{n.lineno} builds an order payload ({why})")
    for scope in scopes:
        per_name = {}
        body = scope.body if isinstance(scope.body, list) else [scope.body]
        for stmt in body:
            for n in ast.walk(stmt):
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) and n is not scope:
                    continue
                target = keys = None
                if isinstance(n, (ast.Assign, ast.AnnAssign)):
                    tgts = n.targets if isinstance(n, ast.Assign) else [n.target]
                    for t in tgts:
                        if isinstance(t, ast.Name) and n.value is not None:
                            per_name.setdefault(t.id, [n.lineno, set()])[1].update(const_keys(n.value))
                        if isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant) and isinstance(t.slice.value, str):
                            target, keys = ast.unparse(t.value), {t.slice.value}
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("update", "setdefault"):
                    target = ast.unparse(n.func.value)
                    keys = {k.arg for k in n.keywords if k.arg}
                    for a in n.args:
                        keys |= const_keys(a)
                    if n.func.attr == "setdefault" and n.args and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
                        keys.add(n.args[0].value)
                if target is not None and keys:
                    per_name.setdefault(target, [n.lineno, set()])[1].update(keys)
        for name, (line, keys) in per_name.items():
            why = _payload_shape(keys)
            if why:
                msg = f"{filename}:{line} builds an order payload on {name!r} ({why})"
                if msg not in out:
                    out.append(msg)
    return out


def test_no_module_outside_the_guards_builds_an_order_payload():
    bad = []
    for f in sorted(ROOT.rglob("*.py")):
        rel = f.relative_to(ROOT)
        if rel.parts[0] in ("tests", ".venv", "venv", "node_modules") or any(part.startswith(".") for part in rel.parts):
            continue
        bad += payload_violations(f.read_text(encoding="utf-8"), rel.as_posix())
    assert not bad, "\n".join(bad)


def test_the_payload_check_sees_the_real_guard_payloads():
    """The shapes are taken from what the guards really send: scanned WITHOUT the exemption, each guard must trip the detector.
    If a guard's payload changes shape so that this stops being true, the detector has gone blind and must be updated."""
    for name in sorted(GUARD_FILES):
        hits = payload_violations((ROOT / name).read_text(encoding="utf-8"), "not-exempt/" + name)
        assert hits, f"detector no longer recognises the order payloads in {name}"
    assert payload_violations((ROOT / PKG / "guard.py").read_text(encoding="utf-8"), f"{PKG}/guard.py") == []


def test_payload_detector_catches_the_shapes():
    cases = {
        "place literal": 'b = {"accountId": a, "contractId": c, "type": 2, "side": 0, "size": 1}',
        "place via dict()": "b = dict(accountId=a, contractId=c, size=1)",
        "place built up by key": 'b = {"accountId": a}\nb["contractId"] = c\nb["size"] = 1',
        "place built by update": 'b = {"accountId": a, "contractId": c}\nb.update(size=1, side=0)',
        "place built by update dict": 'b = {"accountId": a}\nb.update({"contractId": c, "type": 2})',
        "bracket key": 'b["stopLossBracket"] = {"ticks": 8, "type": 4}',
        "take profit key": 'b = {"takeProfitBracket": {"ticks": 8}}',
        "linked order": "b = dict(linkedOrderId=7)",
        "cancel": 'b = {"accountId": a, "orderId": o}',
        "modify": 'b = {"accountId": a, "orderId": o, "stopPrice": 1.0}',
        "close position": 'b = {"accountId": a, "contractId": c}',
        "inside a call": 'await c.post(url, json={"accountId": a, "contractId": c, "size": 1, "customTag": t})',
        "inside a function": 'def f(a, c):\n    b = {"accountId": a}\n    b.setdefault("contractId", c)\n    b["trailPrice"] = 1\n    return b',
        "robinhood place": 'args = {"account_number": acct, "symbol": s, "side": "buy", "quantity": "1", "limit_price": "2"}',
        "robinhood cancel": 'args = {"account_number": acct, "order_id": oid}',
        "robinhood built up": 'args = {"account_number": acct}\nargs["ref_id"] = r',
    }
    for label, src in cases.items():
        assert payload_violations(src, f"{PKG}/llm_chat.py"), f"detector missed: {label}"
        assert payload_violations(src, f"{PKG}/guard.py") == [], label                         # the guard itself is the one exemption


def test_payload_detector_allows_what_the_desk_does_today():
    ok = [
        'rows = await client.post("/api/Order/searchOpen", {"accountId": acct})',                   # a read keyed by account
        'rows = await client.post("/api/Position/searchOpen", {"accountId": acct})',
        'bars = await client.post("/api/History/retrieveBars", {"contractId": c, "live": False, "limit": 500})',
        'view = {"contractId": o.get("contractId"), "side": o.get("side"), "size": o.get("size"), "type": o.get("type")}',   # a view row: no account
        'tag = o.get("customTag")\nside = o["side"]',                                                 # reading a broker row
        'q = {"symbol": s, "side": "long", "qty": 1}',
        'r = await mcp.call("get_equity_orders", {"account_number": acct})',
        'body = {"model": m, "max_tokens": 100, "messages": turns}',
    ]
    for src in ok:
        assert payload_violations(src, f"{PKG}/state.py") == [], src
