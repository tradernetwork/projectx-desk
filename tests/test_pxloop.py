"""Pure state machine of scripts/pxloop.py: no claude, no network, no subprocess."""
import importlib.util
import json
import pathlib

import pytest

_p = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "pxloop.py"
_spec = importlib.util.spec_from_file_location("pxloop", _p)
px = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(px)


def feats():
    return px.normalize_features([
        {"id": "a", "title": "One", "accepts": ["x works"], "status": "done"},
        {"id": "b", "title": "Two", "accepts": ["y works"], "status": "todo"},
        {"id": "c", "title": "Three", "status": "todo"},
    ])


def test_valid_list_parses_and_normalizes():
    raw = json.dumps([{"title": " T ", "description": "d", "accepts": "one criterion"}, {"id": "z", "title": "U"}])
    out = px.parse_feature_list("Here:\n```json\n" + raw + "\n```")
    assert out[0] == {"id": "F001", "title": "T", "description": "d", "accepts": ["one criterion"],
                      "status": "todo", "evidence": ""}
    assert out[1]["id"] == "z" and out[1]["accepts"] == []


def test_object_wrapper_and_duplicate_ids():
    out = px.parse_feature_list(json.dumps({"features": [{"id": "a", "title": "A"}, {"id": "a", "title": "B"}]}))
    assert len({f["id"] for f in out}) == 2


def test_bad_status_normalized_to_todo():
    out = px.normalize_features([{"title": "A", "status": "DONE "}, {"title": "B", "status": "weird"}, {"title": "C"}])
    assert [f["status"] for f in out] == ["done", "todo", "todo"]


@pytest.mark.parametrize("text", ["", "no json here", "[]", '[{"id": "x"}]', "[1, 2]"])
def test_bad_lists_raise(text):
    with pytest.raises(px.FeatureListError):
        px.parse_feature_list(text)


def test_choose_next_first_todo():
    assert px.choose_next(feats())["id"] == "b"
    assert px.choose_next(px.mark_done(px.mark_done(feats(), "b", "e"), "c", "e")) is None


def test_mark_done_sets_evidence_and_is_pure():
    f = feats()
    out = px.mark_done(f, "b", "1670 passed")
    assert out[1]["status"] == "done" and out[1]["evidence"] == "1670 passed"
    assert f[1]["status"] == "todo"
    with pytest.raises(px.FeatureListError):
        px.mark_done(f, "nope", "x")


def test_mark_failed_stays_todo_with_tail():
    out = px.mark_failed(feats(), "b", "FAILED t")
    assert out[1]["status"] == "todo" and out[1]["evidence"] == "FAILED t"


def test_gate_green():
    g = px.parse_gate("....\n1670 passed, 3 skipped in 120.5s\n", 0)
    assert (g["passed"], g["failed"], g["errors"], g["green"], g["new_failures"]) == (1670, 0, 0, True, [])


def test_gate_red_and_unparseable():
    g = px.parse_gate("FAILED tests/test_x.py::t\n2 failed, 1668 passed, 3 skipped in 9s", 1)
    assert (g["passed"], g["failed"], g["green"]) == (1668, 2, False)
    assert px.parse_gate("3 errors in 1.0s")["green"] is False
    assert px.parse_gate("garbage")["green"] is False
    assert px.parse_gate("10 passed", 1)["green"] is False


@pytest.mark.parametrize("path", [
    "projectx_desk/guard.py", "projectx_desk/limits.py", "projectx_desk/net.py", "projectx_desk/lock.py",
    "projectx_desk/client.py", "projectx_desk/mcp.py", "projectx_desk/rh/views.py", "projectx_desk/rh/mcp.py",
    "tests/test_px_guard_pin.py", "tests/test_px_guard_pin_extra.py", "docs/TOPSTEP_RULES.md",
    "data/trades.jsonl", ".env.projectx", ".env",
])
def test_protected_paths_caught(path):
    assert px.protected_paths(["README.md", path]) == [path]


def test_benign_paths_pass():
    ok = ["scripts/pxloop.py", "tests/test_pxloop.py", "docs/AUTOLOOP.md", "projectx_desk/levels.py",
          "projectx_desk/static/desk.js", "feature_list.json"]
    assert px.protected_paths(ok) == []


def test_branch_refusal():
    assert px.branch_refused("main") and px.branch_refused("master") and px.branch_refused("HEAD")
    assert not px.branch_refused("hermes/pxloop")


def test_prompts_carry_rails_and_feature():
    p = px.build_feature_prompt(feats()[1], "boom")
    assert "Two" in p and "y works" in p and "git push" in p and "boom" in p
    assert "parsed" in px.build_init_prompt("spec", "notes", 5, "bad json")


FLAKE = "tests/test_px_respect.py::test_speed_five_timeframes_of_1000_bars"
SUMMARY_FLAKE = f"=== short test summary info ===\nFAILED {FLAKE} - assert 3.1 < 2.0\n1 failed, 1707 passed, 3 skipped in 150s\n"


def test_parse_failures():
    assert px.parse_failures(SUMMARY_FLAKE) == {FLAKE}
    assert px.parse_failures("ERROR tests/a.py - boom\nFAILED tests/b.py::t[x-1] - no\n") == {"tests/a.py", "tests/b.py::t[x-1]"}
    assert px.parse_failures("1670 passed") == set()


def test_is_green_subset_rule():
    assert px.is_green(set(), set())
    assert px.is_green({FLAKE}, {FLAKE})
    assert px.is_green(set(), {FLAKE})
    assert not px.is_green({FLAKE}, set())  # empty baseline: must be empty
    assert not px.is_green({FLAKE, "tests/new.py::t"}, {FLAKE})


def test_gate_accepts_baseline_flake_and_rejects_new():
    g = px.parse_gate(SUMMARY_FLAKE, 1, {FLAKE})
    assert g["green"] and g["passed"] == 1707 and g["new_failures"] == []
    assert "new failures: none" in px.evidence_for_green(g)
    assert not px.parse_gate(SUMMARY_FLAKE, 1, set())["green"]
    two = SUMMARY_FLAKE.replace("1 failed", "2 failed").replace("1707", "1706") \
        .replace("1 failed", "") .replace("=== short", "FAILED tests/new.py::t - x\n=== short", 1)
    two = f"FAILED {FLAKE}\nFAILED tests/new.py::t - x\n2 failed, 1706 passed in 9s"
    g = px.parse_gate(two, 1, {FLAKE})
    assert not g["green"] and g["new_failures"] == ["tests/new.py::t"]
    assert "tests/new.py::t" in px.evidence_for_green(g)


def test_gate_fails_closed_on_unnamed_failures():
    assert not px.parse_gate("5 passed, 1 error in 1s", 1, {FLAKE})["green"]  # collection error names nothing
    assert not px.parse_gate("10 passed", 1, set())["green"]  # non-zero exit, nothing named
    assert not px.parse_gate("", 0, set())["green"]


def test_flaky_deselect_constant():
    assert FLAKE in px.FLAKY_DESELECT
