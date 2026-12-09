"""emit-tests, baseline and drift, exercised end to end on examples/ta."""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "bin", "isomorph")
NODE = shutil.which("node")


def iso(*args, cwd=None):
    return subprocess.run([BIN, *args], capture_output=True, text=True, cwd=cwd or ROOT, timeout=300)


def clean_env():
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)  # generated tests must not need isomorph importable
    return env


def run_pytest(path, cwd):
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", path],
                          capture_output=True, text=True, cwd=cwd, env=clean_env(), timeout=300)


def run_node_test(path, cwd):
    return subprocess.run([NODE, "--test", path], capture_output=True, text=True, cwd=cwd, timeout=300)


@pytest.fixture(scope="module")
def report(tmp_path_factory):
    out = str(tmp_path_factory.mktemp("report") / "r")
    specs = sorted(glob.glob(os.path.join(ROOT, "examples", "ta", "specs", "*.json")))
    r = iso("run", *specs, "--out", out, "--cases", "300", "--seed", "demo")
    assert r.returncode in (0, 1), r.stderr
    for pair in ("median", "rsi"):
        findings = json.load(open(os.path.join(out, "runs", pair, "findings.json")))
        assert any(f.get("status") == "confirmed" for f in findings.values()), pair + ": need a confirmed divergence"
    return out


# ------------------------------------------------------------------ emit-tests

def test_emit_without_truth_is_valid_and_skipped(report, tmp_path):
    dest = str(tmp_path / "t")
    r = iso("emit-tests", "--out", report, "--dest", dest)
    assert r.returncode == 0, r.stderr
    pys = sorted(glob.glob(os.path.join(dest, "test_isomorph_*.py")))
    mjs = sorted(glob.glob(os.path.join(dest, "*.isomorph.test.mjs")))
    assert [os.path.basename(p) for p in pys] == ["test_isomorph_median.py", "test_isomorph_rsi.py"]
    assert [os.path.basename(p) for p in mjs] == ["median.isomorph.test.mjs", "rsi.isomorph.test.mjs"]
    for p in pys:
        src = open(p).read()
        compile(src, p, "exec")
        assert "decide which side is correct, then rerun emit-tests --truth a|b" in src
        assert "isomorph divergence" in src and "seed: demo" in src
        assert "import isomorph" not in src and "from isomorph" not in src
    if NODE:
        for p in mjs:
            r = subprocess.run([NODE, "--check", p], capture_output=True, text=True)
            assert r.returncode == 0, r.stderr
            assert "decide which side is correct, then rerun emit-tests --truth a|b" in open(p).read()
        r = run_node_test(os.path.join(dest, "median.isomorph.test.mjs"), dest)
        assert r.returncode == 0 and "# skipped 2" in r.stdout, r.stdout
    r = run_pytest(dest, dest)  # everything skipped, nothing passes vacuously
    assert r.returncode == 0 and "skipped" in r.stdout and "passed" not in r.stdout, r.stdout


def test_emit_is_deterministic(report, tmp_path):
    a, b = str(tmp_path / "a"), str(tmp_path / "b")
    assert iso("emit-tests", "--out", report, "--dest", a, "--truth", "a").returncode == 0
    assert iso("emit-tests", "--out", report, "--dest", b, "--truth", "a").returncode == 0
    for fn in sorted(os.listdir(a)):
        assert open(os.path.join(a, fn)).read() == open(os.path.join(b, fn)).read()


def test_truth_a_a_side_passes_b_side_fails(report, tmp_path):
    dest = str(tmp_path / "t")
    assert iso("emit-tests", "--out", report, "--dest", dest, "--truth", "a").returncode == 0
    r = run_pytest(dest, dest)
    assert r.returncode == 0, r.stdout
    assert "failed" not in r.stdout and "passed" in r.stdout, r.stdout
    if NODE:
        for pair in ("median", "rsi"):
            r = run_node_test(os.path.join(dest, pair + ".isomorph.test.mjs"), dest)
            assert r.returncode != 0, pair
            assert "isomorph divergence" in r.stdout and "truth side A" in r.stdout


def test_truth_b_flips_the_failing_side(report, tmp_path):
    dest = str(tmp_path / "t")
    assert iso("emit-tests", "--out", report, "--dest", dest, "--truth", "b").returncode == 0
    r = run_pytest(dest, dest)
    assert r.returncode != 0 and "truth side B" in r.stdout, r.stdout
    if NODE:
        r = run_node_test(os.path.join(dest, "median.isomorph.test.mjs"), dest)
        assert r.returncode == 0, r.stdout


def test_emit_unknown_pair_is_an_error(report, tmp_path):
    r = iso("emit-tests", "--out", report, "--dest", str(tmp_path), "--pair", "nope")
    assert r.returncode == 3 and "not found" in r.stderr


def test_emit_single_pair(report, tmp_path):
    dest = str(tmp_path / "t")
    assert iso("emit-tests", "--out", report, "--dest", dest, "--pair", "rsi").returncode == 0
    assert sorted(os.listdir(dest)) == ["rsi.isomorph.test.mjs", "test_isomorph_rsi.py"]


# ------------------------------------------------------------------ stateful (synthetic report dir)

def _stateful_report(tmp_path):
    t = tmp_path / "targets"
    t.mkdir()
    (t / "stack.py").write_text(
        "class Stack:\n    def __init__(self):\n        self.xs = []\n"
        "    def push(self, x):\n        self.xs.append(x)\n"
        "    def pop(self):\n        return self.xs.pop()\n")
    (t / "stack.mjs").write_text(
        "export class Stack {\n  constructor() { this.xs = []; }\n"
        "  push(x) { this.xs.push(x); }\n  pop() { return this.xs.pop(); }\n}\n")
    out = tmp_path / "rep"
    d = out / "runs" / "stk"
    d.mkdir(parents=True)
    spec = {"pair": "stk", "input": {"type": "ops", "ctor": {"type": "tuple", "items": []},
                                     "methods": {"push": [{"type": "int"}], "pop": []}},
            "a": {"root": str(t), "module": "stack.py", "export": "Stack"},
            "b": {"root": str(t), "module": "stack.mjs", "export": "Stack"}, "predicate": {}}
    (d / "spec.json").write_text(json.dumps(spec))
    sh = {"input": {"ctor": [], "ops": [["push", [1]], ["pop", []], ["pop", []]]},
          "a": {"status": "ok", "value": [None, 1, {"$error": {"type": "IndexError", "message": "pop from empty list"}}]},
          "b": {"status": "ok", "value": [{"$undefined": 1}, 1, {"$undefined": 1}]},
          "detail": "x", "path": "$[2]"}
    (d / "findings.json").write_text(json.dumps({"abc123abc123": {
        "sig": "abc123abc123", "status": "confirmed", "diff_class": "err-vs-val", "path": "$[2]", "shrunk": sh,
        "repro": None}}))
    (d / "manifest.json").write_text(json.dumps({"seed": "synthetic"}))
    return str(out)


def test_stateful_trace_assertions(tmp_path):
    out = _stateful_report(tmp_path)
    dest = str(tmp_path / "t")
    assert iso("emit-tests", "--out", out, "--dest", dest, "--truth", "a").returncode == 0
    src = open(os.path.join(dest, "test_isomorph_stk.py")).read()
    assert '"ops"' in src and "SKIPPED" not in src
    r = run_pytest(dest, dest)
    assert r.returncode == 0 and "1 passed" in r.stdout, r.stdout  # A matches its own observed trace
    if NODE:
        r = run_node_test(os.path.join(dest, "stk.isomorph.test.mjs"), dest)
        assert r.returncode != 0 and "truth side A" in r.stdout  # B returns undefined where A raised
    dest2 = str(tmp_path / "t2")
    assert iso("emit-tests", "--out", out, "--dest", dest2, "--truth", "b").returncode == 0
    r = run_pytest(dest2, dest2)
    assert r.returncode != 0
    if NODE:
        assert run_node_test(os.path.join(dest2, "stk.isomorph.test.mjs"), dest2).returncode == 0


def test_unsupported_tag_is_a_labelled_skip_not_a_fake(tmp_path):
    out = _stateful_report(tmp_path)
    fp = os.path.join(out, "runs", "stk", "findings.json")
    f = json.load(open(fp))
    f["abc123abc123"]["shrunk"]["input"]["ops"][0][1] = [{"$date": "2020-01-01T00:00:00"}]
    json.dump(f, open(fp, "w"))
    dest = str(tmp_path / "t")
    assert iso("emit-tests", "--out", out, "--dest", dest, "--truth", "a").returncode == 0
    r = run_pytest(dest, dest)
    assert r.returncode == 0 and "skipped" in r.stdout and "passed" not in r.stdout
    assert "cannot rebuild" in open(os.path.join(dest, "test_isomorph_stk.py")).read()


# ------------------------------------------------------------------ baseline / drift

def _baseline(report, tmp_path):
    base = str(tmp_path / "base.json")
    r = iso("baseline", "--out", report, "--write", base)
    assert r.returncode == 0, r.stderr
    return base


def test_baseline_is_deterministic_and_shaped(report, tmp_path):
    b1, b2 = _baseline(report, tmp_path), str(tmp_path / "base2.json")
    assert iso("baseline", "--out", report, "--write", b2).returncode == 0
    assert open(b1).read() == open(b2).read()
    doc = json.load(open(b1))
    assert doc["schema"] == "isomorph-baseline/1" and doc["seed"] == "demo"
    assert set(doc["pairs"]) == {"median", "rsi"}
    m = doc["pairs"]["median"]
    assert m["verdict"] == "DIVERGENCE" and m["sigs"] == sorted(m["sigs"]) and len(m["sigs"]) == 2
    assert set(m["survived"]) == {"cases", "attacks"} and m["corpus"]
    assert "generated" not in open(b1).read()


def test_drift_same_dir_exits_zero(report, tmp_path):
    base = _baseline(report, tmp_path)
    r = iso("drift", "--baseline", base, "--out", report)
    assert r.returncode == 0, r.stdout + r.stderr
    r = iso("drift", "--baseline", base, "--out", report, "--replay")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "no drift" in r.stdout


def test_drift_fake_signature_not_reproduced(report, tmp_path):
    base = _baseline(report, tmp_path)
    doc = json.load(open(base))
    doc["pairs"]["median"]["sigs"].append("deadbeef0000")
    json.dump(doc, open(base, "w"))
    for extra in ([], ["--replay"]):
        r = iso("drift", "--baseline", base, "--out", report, *extra)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "NOT REPRODUCED at this budget" in r.stdout and "deadbeef0000" in r.stdout
        assert "fixed" not in r.stdout.replace("not evidence of a fix", "")


def test_drift_missing_signature_is_new(report, tmp_path):
    base = _baseline(report, tmp_path)
    doc = json.load(open(base))
    dropped = doc["pairs"]["median"]["sigs"].pop()
    json.dump(doc, open(base, "w"))
    r = iso("drift", "--baseline", base, "--out", report)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "NEW SIGNATURE" in r.stdout and dropped in r.stdout
    rj = iso("drift", "--baseline", base, "--out", report, "--json")
    assert rj.returncode == 1
    assert json.loads(rj.stdout)["new"][0]["sig"] == dropped


def test_drift_evidence_regressions_exit_two(report, tmp_path):
    base = _baseline(report, tmp_path)
    doc = json.load(open(base))
    doc["pairs"]["median"]["proven"] = ["tiny"]  # claim a proof the current run does not have
    doc["pairs"]["rsi"]["survived"]["cases"] += 5000  # claim a bigger budget
    json.dump(doc, open(base, "w"))
    r = iso("drift", "--baseline", base, "--out", report)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "proof_lost" in r.stdout and "smaller_budget" in r.stdout


def test_drift_engine_errors_exit_three(report, tmp_path):
    r = iso("drift", "--baseline", str(tmp_path / "missing.json"), "--out", report)
    assert r.returncode == 3
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    assert iso("drift", "--baseline", str(bad), "--out", report).returncode == 3
    base = _baseline(report, tmp_path)
    assert iso("drift", "--baseline", base, "--out", str(tmp_path / "nowhere")).returncode == 3


def test_compare_verdict_rules():
    from isomorph import drift

    def pair(verdict, sigs=(), proven=(), cases=100):
        return {"verdict": verdict, "sigs": list(sigs), "proven": list(proven), "enum_status": {},
                "survived": {"cases": cases, "attacks": 0}, "corpus": [], "info": {}}

    base = {"pairs": {"p": {k: pair("NO DIVERGENCE FOUND", proven=["d"])[k]
                           for k in ("verdict", "sigs", "proven", "survived", "corpus")}}}
    rep = drift.compare(base, {"p": pair("UNVERIFIABLE", proven=[], cases=50)})
    kinds = sorted(r["kind"] for r in rep["regressions"])
    assert kinds == ["newly_unverifiable", "proof_lost", "smaller_budget"] and rep["exit"] == 2
    rep = drift.compare(base, {"p": pair("NO DIVERGENCE FOUND", proven=["d"])})
    assert rep["exit"] == 0
    rep = drift.compare(base, {})
    assert rep["exit"] == 2 and rep["regressions"][0]["kind"] == "pair_missing"
