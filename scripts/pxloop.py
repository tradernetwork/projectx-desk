#!/usr/bin/env python
"""pxloop: an autonomous coding driver (spec -> feature_list.json -> one fresh `claude -p` session per feature).

    python scripts/pxloop.py init --spec app_spec.txt [--n 40] [--model sonnet] [--out feature_list.json]
    python scripts/pxloop.py run [--max 5] [--model sonnet] [--dry-run] [--list feature_list.json]

State lives only in feature_list.json plus git. Each feature gets a brand new `claude -p` context, then the offline gate
(`env -u PYTHONPATH <venv python> -m pytest -q --deselect <flaky>`) must show NO NEW failures versus a baseline taken once
on the starting tree (failing ids must be a subset of the baseline) before anything is committed.

Rails enforced here, in code: never push, merge, restart or systemctl anything; refuse on main/master; refuse (and unstage)
when the staged diff touches a protected path (the guard, limits, net, lock, client, mcp, rh/*, the guard pin tests, TOPSTEP_RULES,
plus data/ and .env files). Commits use the git identity already configured; this script never sets one.

The top of the file is the pure state machine (no I/O, no subprocess); the driver below it is the only part that spawns anything.
"""
import argparse
import json
import os
import pathlib
import re
import subprocess
import sys

STATUSES = ("todo", "done")

# Timing test, flaky under load (CPU bound on this box). Deselected from the GATE only; it still runs for humans.
FLAKY_DESELECT = ("tests/test_px_respect.py::test_speed_five_timeframes_of_1000_bars",)
BASELINE_NAME = "pxloop_baseline.json"
FAIL_TAIL_CHARS = 1500

# Path rules for the staged diff. Basenames match in any directory.
PROTECTED_BASENAMES = ("guard.py", "limits.py", "net.py", "lock.py", "client.py", "mcp.py")
PROTECTED_BASENAME_PREFIXES = ("test_px_guard_pin", ".env")
PROTECTED_DIR_PARTS = ("rh", "data")  # any path segment (projectx_desk/rh/..., data/...)
PROTECTED_SUBSTRINGS = ("TOPSTEP_RULES",)


class FeatureListError(ValueError):
    pass


# ---------------------------------------------------------------- pure state machine

def extract_json(text):
    """Pull one JSON value out of model output: bare, fenced, or surrounded by prose. Raises FeatureListError."""
    s = (text or "").strip()
    if not s:
        raise FeatureListError("empty output")
    fence = re.search(r"```(?:json)?\s*(.*?)```", s, re.S)
    candidates = [s] + ([fence.group(1).strip()] if fence else [])
    for cand in candidates:
        try:
            return json.loads(cand)
        except ValueError:
            pass
        dec = json.JSONDecoder()
        for m in re.finditer(r"[\[{]", cand):
            try:
                val, _ = dec.raw_decode(cand[m.start():])
                return val
            except ValueError:
                continue
    raise FeatureListError("no JSON found in output")


def normalize_status(value):
    v = str(value or "").strip().lower()
    return v if v in STATUSES else "todo"


def normalize_features(data):
    """List (or {"features": [...]}) of loose dicts -> clean list. Bad status becomes todo; no title raises."""
    if isinstance(data, dict):
        data = data.get("features")
    if not isinstance(data, list) or not data:
        raise FeatureListError("feature list must be a non-empty JSON list")
    out, seen = [], set()
    for i, raw in enumerate(data, 1):
        if not isinstance(raw, dict):
            raise FeatureListError(f"feature {i} is not an object")
        title = str(raw.get("title") or "").strip()
        if not title:
            raise FeatureListError(f"feature {i} has no title")
        fid = str(raw.get("id") or "").strip() or f"F{i:03d}"
        if fid in seen:
            fid = f"{fid}-{i}"
        seen.add(fid)
        accepts = raw.get("accepts")
        if isinstance(accepts, str):
            accepts = [accepts]
        if not isinstance(accepts, list):
            accepts = []
        out.append({
            "id": fid,
            "title": title,
            "description": str(raw.get("description") or "").strip(),
            "accepts": [str(a).strip() for a in accepts if str(a).strip()],
            "status": normalize_status(raw.get("status")),
            "evidence": str(raw.get("evidence") or ""),
        })
    return out


def parse_feature_list(text):
    return normalize_features(extract_json(text))


def choose_next(features):
    """First feature whose status is todo, or None."""
    for f in features:
        if f.get("status") == "todo":
            return f
    return None


def _replace(features, fid, **changes):
    found = False
    out = []
    for f in features:
        if f.get("id") == fid:
            f = {**f, **changes}
            found = True
        out.append(f)
    if not found:
        raise FeatureListError(f"unknown feature id {fid!r}")
    return out


def mark_done(features, fid, evidence):
    return _replace(features, fid, status="done", evidence=str(evidence))


def mark_failed(features, fid, evidence):
    """Stays todo; the failure tail is kept so the next session (and a human) can see it."""
    return _replace(features, fid, status="todo", evidence=str(evidence))


def parse_failures(text):
    """Failing test ids from pytest's short summary (FAILED / ERROR lines). Set of node ids."""
    return set(re.findall(r"^(?:FAILED|ERROR) (\S+)", text or "", re.M))


def is_green(failures, baseline):
    """Accept when every failing id is already in the baseline. An empty baseline means the set must be empty."""
    return set(failures) <= set(baseline or ())


def parse_gate(output, returncode=None, baseline=()):
    """pytest -q output -> counts, failure ids, NEW failures and a verdict. Fail closed: needs >=1 pass; failure counts
    that the summary cannot name (collection error, crash) are never accepted; a non-zero exit with no named failure
    is never accepted."""
    text = output or ""

    def count(word):
        m = re.findall(r"(\d+) " + word, text)
        return int(m[-1]) if m else 0

    passed, failed, errors = count("passed"), count("failed"), count("errors?")
    failures = parse_failures(text)
    new = sorted(failures - set(baseline or ()))
    named = len(failures) >= failed + errors
    clean_exit = returncode in (None, 0) or bool(failures)
    green = passed > 0 and named and clean_exit and is_green(failures, baseline)
    return {"passed": passed, "failed": failed, "errors": errors, "failures": sorted(failures),
            "new_failures": new, "green": green}


def protected_paths(paths):
    """Staged path names that a loop must never commit. Empty list = fine."""
    bad = []
    for p in paths:
        p = (p or "").strip().replace("\\", "/")
        if not p:
            continue
        parts = p.split("/")
        base = parts[-1]
        if (base in PROTECTED_BASENAMES
                or base.startswith(PROTECTED_BASENAME_PREFIXES)
                or any(seg in PROTECTED_DIR_PARTS for seg in parts[:-1])
                or any(s in p for s in PROTECTED_SUBSTRINGS)):
            bad.append(p)
    return bad


def branch_refused(branch):
    return (branch or "").strip() in ("main", "master", "HEAD", "")


def evidence_for_green(gate):
    new = ", ".join(gate.get("new_failures") or []) or "none"
    return f"{gate['passed']} passed; new failures: {new}"


def tail(text, n=FAIL_TAIL_CHARS):
    return (text or "")[-n:]


# ---------------------------------------------------------------- prompts

INIT_RULES = (
    "Output JSON ONLY: a single JSON list, no prose, no code fence. Each element is an object with keys "
    '"id" (short, unique), "title" (imperative, one line, used as the commit subject), "description", '
    '"accepts" (a list of testable acceptance criteria, each checkable by an offline pytest), '
    '"status" (always "todo") and "evidence" (always ""). Order features so each can be done alone, smallest first. '
    "Never plan a feature that touches the guard, limits, net, lock, client, mcp, rh/*, the guard pin tests or the Topstep rules; "
    "never one that pushes, merges, deploys or restarts anything."
)

CODE_RULES = (
    "Rules: work only in this worktree; implement ONLY this feature; add or update offline tests; update AGENTS.md or docs "
    "if behaviour changes. Do not edit guard.py, limits.py, net.py, lock.py, client.py, mcp.py, rh/*, the guard pin tests or "
    "docs/TOPSTEP_RULES.md. Never read .env files or data/. Never run git push, git merge, git commit, systemctl or start the desk; "
    "the driver commits after the gate passes. No network. Stop when the feature's acceptance criteria are met."
)


def build_init_prompt(spec, repo_notes, n=None, parse_error=None):
    want = f"about {n}" if n else "a sensible number of"
    p = (f"You are the initializer for an autonomous coding loop. Read the spec and repo conventions, then produce {want} "
         f"testable features.\n\n{INIT_RULES}\n\n=== SPEC ===\n{spec}\n\n=== REPO CONVENTIONS ===\n{repo_notes}\n")
    if parse_error:
        p += f"\nYour previous answer could not be parsed ({parse_error}). Reply with the JSON list only.\n"
    return p


def build_feature_prompt(feature, previous_evidence=""):
    crit = "\n".join(f"- {a}" for a in feature.get("accepts", [])) or "- (none listed; keep the change small and tested)"
    p = (f"Implement ONE feature in a fresh context. Read AGENTS.md first.\n\nFeature {feature['id']}: {feature['title']}\n"
         f"{feature.get('description', '')}\n\nAcceptance criteria:\n{crit}\n\n{CODE_RULES}\n")
    if previous_evidence:
        p += f"\nA previous attempt failed the gate with this tail; fix that:\n{previous_evidence}\n"
    return p


# ---------------------------------------------------------------- I/O driver (not unit tested)

ROOT = pathlib.Path(__file__).resolve().parent.parent
DENY_TOOLS = "Bash(git push:*),Bash(git merge:*),Bash(git commit:*),Bash(systemctl:*),Bash(curl:*),Bash(wget:*),Bash(sudo:*)"


def _run(cmd, **kw):
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, **kw)


def _git(*args):
    r = _run(["git", *args])
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def current_branch():
    return _git("rev-parse", "--abbrev-ref", "HEAD")[1].strip()


def venv_python():
    env = os.environ.get("PXLOOP_PYTHON")
    if env:
        return env
    for cand in (ROOT / ".venv" / "bin" / "python", pathlib.Path.home() / "pxdev" / ".venv" / "bin" / "python"):
        if cand.exists():
            return str(cand)
    return sys.executable


def run_claude(prompt, model, edit=False):
    cmd = ["claude", "-p", prompt, "--model", model]
    if edit:
        cmd += ["--allowedTools", "Read,Edit,Write,Glob,Grep,Bash", "--disallowedTools", DENY_TOOLS,
                "--permission-mode", "acceptEdits"]
    else:
        cmd += ["--allowedTools", "Read,Glob,Grep"]
    r = _run(cmd)
    return r.returncode, r.stdout or ""


def gate_cmd():
    cmd = ["env", "-u", "PYTHONPATH", venv_python(), "-m", "pytest", "-q"]
    for t in FLAKY_DESELECT:
        cmd += ["--deselect", t]
    return cmd


def run_gate(baseline=()):
    r = _run(gate_cmd())
    out = (r.stdout or "") + (r.stderr or "")
    return parse_gate(out, r.returncode, baseline), out


def load_baseline(path):
    p = pathlib.Path(path)
    if not p.exists():
        return None
    try:
        return set(json.loads(p.read_text(encoding="utf-8"))["failures"])
    except (ValueError, KeyError, TypeError):
        return None


def save_baseline(path, failures):
    import datetime
    doc = {"failures": sorted(failures), "deselect": list(FLAKY_DESELECT),
           "at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}
    tmp = pathlib.Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_list(path):
    return normalize_features(json.loads(pathlib.Path(path).read_text(encoding="utf-8")))


def save_list(path, features):
    tmp = pathlib.Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(features, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def cmd_init(args):
    spec = pathlib.Path(args.spec).read_text(encoding="utf-8")
    notes = ""
    for name in ("AGENTS.md", "docs/ROADMAP.md"):
        p = ROOT / name
        if p.exists():
            notes += f"\n--- {name} ---\n{p.read_text(encoding='utf-8')}\n"
    err = None
    for attempt in (1, 2):
        rc, out = run_claude(build_init_prompt(spec, notes, args.n, err), args.model)
        try:
            features = parse_feature_list(out)
            break
        except FeatureListError as e:
            err = str(e)
            print(f"pxloop init: attempt {attempt} not parseable: {err}", file=sys.stderr)
    else:
        print("pxloop init: FAILED, no valid feature list after one retry", file=sys.stderr)
        return 1
    save_list(args.out, features)
    print(f"pxloop init: wrote {len(features)} features to {args.out}")
    return 0


def cmd_run(args):
    branch = current_branch()
    if branch_refused(branch):
        print(f"pxloop: refusing to run on branch {branch!r}; use a worktree branch", file=sys.stderr)
        return 2
    features = load_list(args.list)
    bpath = pathlib.Path(args.list).resolve().parent / BASELINE_NAME
    baseline = load_baseline(bpath)
    if baseline is None:
        if args.dry_run:
            print(f"pxloop: no baseline at {bpath}; a real run would take one first (suite on the starting tree)")
            baseline = set()
        else:
            gate0, out0 = run_gate(set())
            if gate0["passed"] == 0 or gate0["failed"] + gate0["errors"] > len(gate0["failures"]):
                print("pxloop: cannot baseline (no passes or unnamed failures):\n" + tail(out0, 600), file=sys.stderr)
                return 1
            baseline = set(gate0["failures"])
            save_baseline(bpath, baseline)
            print(f"pxloop: baseline recorded, {gate0['passed']} passed, {len(baseline)} pre-existing failure(s)")
    done_this_run = 0
    for _ in range(args.max):
        feat = choose_next(features)
        if feat is None:
            print("pxloop: no todo features left")
            break
        print(f"pxloop: {feat['id']} {feat['title']}")
        if args.dry_run:
            print(f"  would run: claude -p <prompt> --model {args.model}")
            print("  would gate: " + " ".join(gate_cmd()) + " (no new failures vs baseline)")
            print("  would commit on green (never push) and mark done")
            features = mark_done(features, feat["id"], "dry-run")  # in memory only, to list the queue
            continue
        run_claude(build_feature_prompt(feat, feat.get("evidence", "")), args.model, edit=True)
        gate, out = run_gate(baseline)
        if not gate["green"]:
            features = mark_failed(features, feat["id"], tail(out))
            save_list(args.list, features)
            print(f"  RED ({gate['passed']} passed, {gate['failed']} failed, {gate['errors']} errors, "
                  f"new: {gate['new_failures'] or 'none'}); left todo")
            continue
        features = mark_done(features, feat["id"], evidence_for_green(gate))
        save_list(args.list, features)
        _git("add", "-A")
        _, names = _git("diff", "--cached", "--name-only")
        bad = protected_paths(names.splitlines())
        if bad:
            _git("reset", "-q")
            features = mark_failed(features, feat["id"], "REFUSED protected paths: " + ", ".join(bad))
            save_list(args.list, features)
            print("pxloop: REFUSED, staged diff touches protected paths (unstaged, nothing committed):", file=sys.stderr)
            for p in bad:
                print(f"  {p}", file=sys.stderr)
            return 3
        rc, msg = _git("commit", "-m", feat["title"])
        if rc != 0:
            print(f"pxloop: commit failed: {tail(msg, 400)}", file=sys.stderr)
            return 1
        done_this_run += 1
        print(f"  GREEN {evidence_for_green(gate)}; committed")
    if args.dry_run:
        print("pxloop: dry run, nothing spawned, nothing written")
    else:
        print(f"pxloop: {done_this_run} feature(s) committed")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pxloop")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pi = sub.add_parser("init", help="spec file -> feature_list.json")
    pi.add_argument("--spec", required=True)
    pi.add_argument("--n", type=int, default=None)
    pi.add_argument("--model", default="sonnet")
    pi.add_argument("--out", default=str(ROOT / "feature_list.json"))
    pr = sub.add_parser("run", help="implement todo features one fresh session at a time")
    pr.add_argument("--max", type=int, default=1)
    pr.add_argument("--model", default="sonnet")
    pr.add_argument("--dry-run", action="store_true")
    pr.add_argument("--list", default=str(ROOT / "feature_list.json"))
    args = ap.parse_args(argv)
    return cmd_init(args) if args.cmd == "init" else cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
