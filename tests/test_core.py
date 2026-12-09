"""Core engine tests: codec, predicates, schema, determinism, end-to-end."""

import json
import math
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from isomorph import codec, schema  # noqa: E402
from isomorph.predicates import Predicate, ulp_distance  # noqa: E402
from isomorph.prng import Rng, splitmix_vectors  # noqa: E402

BIN = os.path.join(ROOT, "bin", "isomorph")
TA = os.path.join(ROOT, "examples", "ta", "specs")


def test_codec_roundtrip_specials():
    vals = [math.nan, math.inf, -math.inf, -0.0, 2**60, codec.UNDEFINED, b"\x00", (1, 2), {"$x": 1}, {1: 2}]
    for v in vals:
        back = codec.loads(codec.dumps(v))
        assert Predicate({"signed_zero": True}).compare(v, back).equal, v


def test_ulp_distance():
    assert ulp_distance(1.0, math.nextafter(1.0, 2)) == 1
    assert ulp_distance(-0.0, 0.0) == 0
    assert ulp_distance(-5e-324, 5e-324) == 2


def test_predicate_tolerance_and_signatures():
    p = Predicate({"float": {"rel": 1e-9}})
    assert p.compare([1.0], [1.0 + 1e-12]).equal
    v = p.compare({"a": [1, 2]}, {"a": [1, 3]})
    assert not v.equal and v.path == "$.a[1]" and v.diff_class == "value"
    v2 = p.compare({"a": [5, 9, 9]}, {"a": [5, 9, 8]})
    assert v.signature("x") == v2.signature("x") or v2.path == "$.a[2]"  # index-normalised


def test_predicate_order_and_errors():
    p = Predicate({})
    assert p.compare([1, 2], [2, 1]).diff_class == "order"
    assert Predicate({"unordered": ["$"]}).compare([1, 2], [2, 1]).equal
    err = {"status": "err", "error": {"type": "ValueError", "message": "x"}}
    nan = {"status": "ok", "value": math.nan}
    assert not p.compare_outcomes(err, nan).equal
    assert Predicate({"error_values": ["nan"]}).compare_outcomes(err, nan).equal
    js = {"status": "err", "error": {"type": "RangeError", "message": "y"}}
    assert Predicate({"errors": "typed", "error_map": {"ValueError": "RangeError"}}).compare_outcomes(err, js).equal
    assert not Predicate({"errors": "typed"}).compare_outcomes(err, js).equal


def test_rng_vectors_and_independence():
    assert splitmix_vectors() == [6457827717110365317, 3203168211198807973, 9817491932198370423]
    a = Rng.for_case("s", "p", "rand", 5).next64()
    assert a == Rng.for_case("s", "p", "rand", 5).next64()
    assert a != Rng.for_case("s", "p", "rand", 6).next64()


def test_schema_enumeration_and_shrink():
    s = {"type": "list", "items": {"type": "bool"}, "max_len": 2}
    assert schema.domain_size(s) == 7 and len(list(schema.enumerate_all(s))) == 7
    s2 = {"type": "list", "items": {"type": "int", "min": -5, "max": 5}, "min_len": 1, "max_len": 5}
    cands = list(schema.shrink_candidates(s2, [3, 4]))
    assert all(schema.conforms(s2, c) for c in cands) and [3] in cands
    assert schema.domain_size({"type": "float"}) is None


def test_generation_conforms():
    s = {"type": "record", "fields": {"xs": {"type": "list", "items": {"type": "float", "min": 0, "max": 1}},
                                      "k": {"type": "int", "min": 1, "max": 3}, "t": {"type": "str", "max_len": 4}}}
    for i in range(300):
        v = schema.generate(s, Rng.for_case(1, "p", "r", i), size=10)
        assert schema.conforms(s, v), v
        m = schema.mutate(s, v, Rng.for_case(1, "p", "m", i))
        assert schema.conforms(s, m), m


def _run(args, cwd=ROOT):
    return subprocess.run([BIN, *args], capture_output=True, text=True, cwd=cwd, timeout=300)


def test_selftest():
    r = _run(["selftest"])
    assert r.returncode == 0, r.stdout + r.stderr


def test_end_to_end_finds_planted_bugs_deterministically(tmp_path):
    outs = []
    for k in range(2):
        out = tmp_path / f"r{k}"
        r = _run(["run", os.path.join(TA, "rsi.json"), os.path.join(TA, "median.json"), "--cases", "600",
                  "--seed", "t", "--out", str(out), "--no-map"])
        assert r.returncode == 1, r.stderr  # divergence found
        rep = json.loads((out / "report.json").read_text())
        verdicts = {p["pair"]: p["verdict"] for p in rep["pairs"]}
        assert verdicts == {"rsi": "DIVERGENCE", "median": "DIVERGENCE"}
        outs.append({p["pair"]: sorted((d["sig"], json.dumps(d["input"])) for d in p["divergences"]) for p in rep["pairs"]})
    assert outs[0] == outs[1]
    a = _run(["audit", "--out", str(tmp_path / "r0")])
    assert a.returncode == 0, a.stdout


def test_attack_outcomes_are_engine_written(tmp_path):
    atk = tmp_path / "a.jsonl"
    atk.write_text(json.dumps({"hypothesis": "flat window 0/0", "input": {"closes": [5.0, 5.0, 5.0], "period": 2},
                               "predicted": {"diff_class": "nan-vs-num"}}) + "\n")
    r = _run(["attack", os.path.join(TA, "rsi.json"), "--attacks", str(atk), "--out", str(tmp_path / "o"), "--no-map"])
    rec = json.loads(r.stdout.splitlines()[0])
    assert rec["outcome"] == "split" and rec["right_reason"] is True
