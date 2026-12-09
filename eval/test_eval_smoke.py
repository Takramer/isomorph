"""Smoke test for the seeded-mutation benchmark (`isomorph eval`).

Fast: one pair at --budget small, plus static checks that every mutant in
the suite is well-formed and applies exactly once. Run with
    python3 -m pytest eval -q
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from isomorph import evalsuite  # noqa: E402
from isomorph import spec as specmod  # noqa: E402

NODE = shutil.which("node")
SMOKE_PAIR = "money"


def test_every_mutant_applies_exactly_once(tmp_path):
    pairs = evalsuite.discover(evalsuite.DEFAULT_SUITE)
    assert len(pairs) >= 5
    for p in pairs:
        assert p["mutants"], p["name"] + " has no mutants"
        for m in p["mutants"]:
            dest = tmp_path / p["name"] / m["id"]
            evalsuite._copy_pair(p["dir"], str(dest))
            spec = specmod.load(str(dest / "spec.json"))
            target = evalsuite.apply_mutant(str(dest), spec, m)
            with open(os.path.join(p["dir"], os.path.basename(target)), encoding="utf-8") as f:
                original = f.read()
            with open(target, encoding="utf-8") as f:
                assert f.read() != original


def test_ambiguous_replacement_is_rejected(tmp_path):
    p = evalsuite.discover(evalsuite.DEFAULT_SUITE, [SMOKE_PAIR])[0]
    dest = str(tmp_path / "copy")
    evalsuite._copy_pair(p["dir"], dest)
    spec = specmod.load(os.path.join(dest, "spec.json"))
    bad = {"id": "x", "side": "b", "kind": "behavioral", "replace": [{"old": "const", "new": "let"}]}
    with pytest.raises(evalsuite.EvalError):
        evalsuite.apply_mutant(dest, spec, bad)


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_small_budget_baseline_clean_and_scoring(tmp_path):
    # baseline + one easy behavioral mutant + the equivalent mutant
    r = subprocess.run(
        [sys.executable, "-m", "isomorph", "eval", "--pairs", SMOKE_PAIR, "--budget", "small",
         "--mutants", "leftover-cents-to-last,divmod-unrolled", "--out", str(tmp_path / "work"),
         "--json", "--quiet"],
        capture_output=True, text=True, cwd=ROOT, timeout=300,
        env={**os.environ, "PYTHONPATH": ROOT})
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    rows = {row["variant"]: row for row in doc["results"]}
    base = rows["baseline"]
    assert base["outcome"] == "CLEAN" and base["confirmed"] == 0
    assert base["engine_verdict"] == "NO DIVERGENCE FOUND"
    assert rows["divmod-unrolled"]["outcome"] == "CLEAN"
    det = rows["leftover-cents-to-last"]
    assert det["outcome"] == "DETECTED"
    assert all(f.get("baseline_replay") == "agrees" for f in det["findings"] if f["status"] == "confirmed")
    assert doc["totals"]["false_positives"] == 0
    assert "timing" in doc and "generated_at" in doc["timing"]
