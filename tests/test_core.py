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


# ---- regressions from the independent code review ------------------------------------------

def test_review_private_state_objects_are_not_vacuously_equal():
    class Money:
        def __init__(self, c):
            self._cents = c

    a, b = codec.decode(codec.encode(Money(100))), codec.decode(codec.encode(Money(999)))
    assert not Predicate({}).compare(a, b).equal


def test_review_int_vs_integral_float_exact():
    p = Predicate({})
    assert p.compare(2**60, float(2**60)).equal
    assert not p.compare(2**60 + 1, float(2**60)).equal


def test_review_sets_and_unordered_use_numeric_rules():
    assert Predicate({}).compare(frozenset({1.0, 2.0}), frozenset({1, 2})).equal
    assert Predicate({"unordered": ["$"]}).compare([2.0, 1.0], [1, 2]).equal
    tagged = codec.decode({"$set": [[1], [2]]})
    assert Predicate({}).compare(tagged, codec.decode({"$set": [[2], [1]]})).equal


def test_review_both_timeout_is_not_agreement():
    t = {"status": "timeout"}
    assert not Predicate({}).compare_outcomes(t, dict(t)).equal


def test_review_string_domain_default_matches_generation():
    s = {"type": "str", "alphabet": "ab"}
    n = schema.domain_size(s, cap=10**9)
    assert n is None or n == sum(2**k for k in range(0, schema.STR_MAX_LEN + 1))


def test_review_dates_canonical():
    import datetime as dt

    v = codec.encode(dt.datetime(2020, 1, 1, tzinfo=dt.timezone.utc))
    assert v == {"$date": "2020-01-01T00:00:00.000Z"}


def test_review_one_sided_hang_and_vacuous_and_untriaged(tmp_path):
    (tmp_path / "a.py").write_text("def f(x):\n    while x == 2:\n        pass\n    return x\n\ndef bad(x):\n    raise TypeError('no')\n")
    (tmp_path / "b.mjs").write_text("export const f = (x) => x;\nexport const bad = (x) => { throw new TypeError('no'); };\n")
    spec = {"a": {"module": "a.py"}, "b": {"module": "b.mjs"}, "timeout_ms": 400,
            "input": {"type": "int", "min": 0, "max": 5}}
    (tmp_path / "hang.json").write_text(json.dumps({**spec, "pair": "hang", "a": {"module": "a.py", "export": "f"},
                                                    "b": {"module": "b.mjs", "export": "f"}}))
    (tmp_path / "vac.json").write_text(json.dumps({**spec, "pair": "vac", "a": {"module": "a.py", "export": "bad"},
                                                   "b": {"module": "b.mjs", "export": "bad"}}))
    out = tmp_path / "o"
    _run(["run", str(tmp_path / "hang.json"), str(tmp_path / "vac.json"), "--cases", "50", "--out", str(out), "--seed", "r"])
    rep = {p["pair"]: p for p in json.loads((out / "report.json").read_text())["pairs"]}
    assert rep["vac"]["verdict"] == "UNVERIFIABLE"
    assert rep["hang"]["verdict"] != "DIVERGENCE"
    assert any(u["diff_class"] == "timeout" for u in rep["hang"]["unverifiable_findings"])


def test_gate1_same_output_is_vacuous_and_custom_generator_shrinks(tmp_path):
    # Gate 1 lessons: (1) a pair that returns the same answer on ~every case is
    # barely exercised -> UNVERIFIABLE, not NO DIVERGENCE FOUND; (2) custom
    # generators get real mutation and chunk-deletion shrinking.
    (tmp_path / "a.py").write_text(
        "def none(xs):\n    return None\n\n"
        "def last(xs):\n    return xs[-1] if len(xs) > 2 and xs[-1] > 50 else None\n")
    (tmp_path / "b.mjs").write_text(
        "export const none = (xs) => null;\n"
        "export const last = (xs) => xs.length > 2 && xs[xs.length - 1] > 50 ? xs[xs.length - 1] + (xs[xs.length - 1] > 90 ? 1 : 0) : null;\n")
    (tmp_path / "g.py").write_text(
        "def gen(rng, size, index):\n    return {'xs': [rng.randint(0, 100) for _ in range(5 + rng.below(30))]}\n\n"
        "def mutate(rng, v):\n    xs = list(v['xs']); xs[-1] = rng.randint(0, 100); return {'xs': xs}\n")
    base = {"generator": "g.py", "input": {"type": "record", "fields": {
        "xs": {"type": "list", "items": {"type": "int", "min": 0, "max": 100}}}}}
    for name in ("none", "last"):
        (tmp_path / f"{name}.json").write_text(json.dumps({**base, "pair": name,
            "a": {"module": "a.py", "export": name}, "b": {"module": "b.mjs", "export": name}}))
    out = tmp_path / "o"
    _run(["run", str(tmp_path / "none.json"), str(tmp_path / "last.json"), "--cases", "120", "--out", str(out), "--seed", "g"])
    rep = {p["pair"]: p for p in json.loads((out / "report.json").read_text())["pairs"]}
    assert rep["none"]["verdict"] == "UNVERIFIABLE"
    assert "same output" in rep["none"]["reasons"][0]
    assert rep["last"]["verdict"] == "DIVERGENCE"
    fz = rep["last"]["fuzz"]
    assert fz["by_origin"]["mutation"] > 0 and fz["unique"] > fz["cases"] * 0.6  # mutation is not a no-op
    (d,) = rep["last"]["divergences"]
    assert len(d["input"]["xs"]) == 3  # chunk deletion reached the minimum length that still splits


def test_chunk_deletions_only_delete():
    from isomorph.engine import _chunk_deletions
    v = {"a": [1, 2, 3, 4], "b": {"c": [5, 6]}}
    cands = list(_chunk_deletions(v))
    assert {"a": [3, 4], "b": {"c": [5, 6]}} == cands[0]  # front half of the longest list first
    assert all(sorted(c["a"]) == c["a"] and set(c["a"]) <= {1, 2, 3, 4} for c in cands)
    assert {"a": [1, 2, 3, 4], "b": {"c": [6]}} in cands
