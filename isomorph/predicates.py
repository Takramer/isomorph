"""Equality predicates. All comparison happens here, in the orchestrator;
workers only encode. A comparison returns a Verdict with the first
differing path and a diff class, from which a stable divergence signature
is derived.

Predicate config (the spec's "predicate" object), all optional:

  float:        "exact" | {"abs": 1e-9, "rel": 1e-9, "ulp": 4}
                (rel always gets an abs floor; see below)
  nan_equal:    true   NaN == NaN
  signed_zero:  false  -0.0 == 0.0 unless true
  strict_types: false  1 == 1.0 unless true (JS can't tell them apart)
  undefined_is_null: false
  missing_is_undefined: true   {a: undefined} == {}
  compare_class: false  class names of objects ignored (they differ across languages)
  errors:       "any" | "typed"     both-throw counts as agreement ("any"),
                                    or only if error_map maps A's type to B's
  error_map:    {"ValueError": "RangeError", "*": "*"}
  error_values: ["nan", "null", "undefined"]   values that count as "an error"
                                    when the other side throws
  unordered:    ["$", "$.items"]    list paths compared as multisets
  ignore:       ["$.debug"]         paths excluded from comparison
"""

from __future__ import annotations

import hashlib
import math
import re
import struct
from dataclasses import dataclass, field
from typing import Any

from .codec import UNDEFINED, Tagged, canonical_key, encode

STACK_TYPES = {"RecursionError", "StackOverflow"}
_STACK_MSG = re.compile(r"Maximum call stack", re.I)


def canonical_error_type(err: dict) -> str:
    t = err.get("type", "Error")
    if t in STACK_TYPES or (t == "RangeError" and _STACK_MSG.search(err.get("message", ""))):
        return "StackOverflow"
    return t


@dataclass
class Stats:
    """Accumulated across a run: what tolerance is hiding."""

    compared_floats: int = 0
    exact_mismatch: int = 0  # float leaves that differ bitwise but passed tolerance
    max_ulp: int = 0
    ulp_hist: dict = field(default_factory=dict)  # log2 bucket -> count
    near_misses: list = field(default_factory=list)  # (ulp, case_ref) for slack audit

    def record_ulp(self, d: int) -> None:
        self.compared_floats += 1
        if d:
            self.exact_mismatch += 1
        if d > self.max_ulp:
            self.max_ulp = d
        b = 0 if d == 0 else d.bit_length()
        self.ulp_hist[b] = self.ulp_hist.get(b, 0) + 1

    def to_json(self) -> dict:
        return {"compared_floats": self.compared_floats, "exact_mismatch": self.exact_mismatch,
                "max_ulp": self.max_ulp, "ulp_hist_log2": {str(k): v for k, v in sorted(self.ulp_hist.items())}}


@dataclass
class Verdict:
    equal: bool
    path: str = "$"
    diff_class: str = ""
    kind_a: str = ""
    kind_b: str = ""
    detail: str = ""
    max_ulp: int = 0  # largest ULP gap among leaves that passed tolerance

    def signature(self, pair: str) -> str:
        if self.equal:
            return ""
        norm = re.sub(r"\[\d+\]", "[*]", self.path)
        raw = "|".join([pair, self.kind_a, self.kind_b, norm, self.diff_class])
        return hashlib.sha256(raw.encode()).hexdigest()[:12]


def ulp_distance(a: float, b: float) -> int:
    def ordered(x: float) -> int:
        i = struct.unpack("<q", struct.pack("<d", x))[0]
        return i if i >= 0 else -(i & 0x7FFFFFFFFFFFFFFF)

    if math.isnan(a) or math.isnan(b):
        return 0 if (math.isnan(a) and math.isnan(b)) else 2**64
    return abs(ordered(a) - ordered(b))


def kind(v: Any) -> str:
    if v is UNDEFINED:
        return "undefined"
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, float):
        if math.isnan(v):
            return "nan"
        if math.isinf(v):
            return "inf"
        return "num"
    if isinstance(v, int):
        return "num"
    if isinstance(v, str):
        return "str"
    if isinstance(v, (list, tuple)):
        return "list"
    if isinstance(v, (set, frozenset)):
        return "set"
    if isinstance(v, dict):
        return "map"
    if isinstance(v, bytes):
        return "bytes"
    if isinstance(v, Tagged):
        if v.tag == "$error":
            return "err:" + canonical_error_type(v.payload)
        if v.tag == "$object":
            return "object"
        return v.tag.lstrip("$")
    return type(v).__name__


class Predicate:
    def __init__(self, cfg: dict | None = None):
        cfg = dict(cfg or {})
        self.cfg = cfg
        f = cfg.get("float", "exact")
        self.exact = f == "exact"
        self.abs_tol = 0.0 if self.exact else float(f.get("abs", 0.0))
        self.rel_tol = 0.0 if self.exact else float(f.get("rel", 0.0))
        self.ulp_tol = 0 if self.exact else int(f.get("ulp", 0))
        if self.rel_tol and not self.abs_tol:
            # relative tolerance is meaningless at 0; give it a floor
            self.abs_tol = self.rel_tol * 1e-12
        self.nan_equal = cfg.get("nan_equal", True)
        self.signed_zero = cfg.get("signed_zero", False)
        self.strict_types = cfg.get("strict_types", False)
        self.undefined_is_null = cfg.get("undefined_is_null", False)
        self.missing_is_undefined = cfg.get("missing_is_undefined", True)
        self.compare_class = cfg.get("compare_class", False)
        self.errors = cfg.get("errors", "any")
        self.error_map = cfg.get("error_map", {})
        self.error_values = set(cfg.get("error_values", []))
        self.unordered = [_compile_path(p) for p in cfg.get("unordered", [])]
        self.ignore = [_compile_path(p) for p in cfg.get("ignore", [])]

    def describe(self) -> str:
        if self.exact:
            fl = "exact floats"
        else:
            parts = []
            if self.abs_tol:
                parts.append(f"abs {self.abs_tol:g}")
            if self.rel_tol:
                parts.append(f"rel {self.rel_tol:g}")
            if self.ulp_tol:
                parts.append(f"{self.ulp_tol} ULP")
            fl = "floats within " + " or ".join(parts)
        bits = [fl, "NaN==NaN" if self.nan_equal else "NaN!=NaN",
                "-0 distinct" if self.signed_zero else "-0==0",
                f"errors:{self.errors}"]
        if self.error_values:
            bits.append("throw~" + "/".join(sorted(self.error_values)))
        if self.unordered:
            bits.append("unordered " + ",".join(p.pattern for p in self.unordered))
        if self.ignore:
            bits.append("ignore " + ",".join(p.pattern for p in self.ignore))
        return "; ".join(bits)

    # ---------------------------------------------------------- outcomes

    def compare_outcomes(self, a: dict, b: dict, stats: Stats | None = None) -> Verdict:
        """a/b are decoded outcomes: {"status": "ok"|"err"|"timeout"|"crash", "value"|"error"}."""
        sa, sb = a["status"], b["status"]
        if sa in ("timeout", "crash") or sb in ("timeout", "crash"):
            # never agreement: a hang on both sides is no evidence either way
            return Verdict(False, "$", sa if sa in ("timeout", "crash") else sb,
                           _okind(a), _okind(b), "both sides did not complete" if sa == sb else "one side did not complete")
        if sa == "err" and sb == "err":
            return self._cmp_errors(a["error"], b["error"])
        if sa == "err" or sb == "err":
            val = b["value"] if sa == "err" else a["value"]
            if self._value_counts_as_error(val):
                return Verdict(True)
            return Verdict(False, "$", "err-vs-val" if sa == "err" else "val-vs-err", _okind(a), _okind(b),
                           "one side throws, the other returns")
        v = self.compare(a["value"], b["value"], stats)
        if v.equal and ("mutated" in a or "mutated" in b):
            ma, mb = a.get("mutated"), b.get("mutated")
            if (ma is None) != (mb is None):
                return Verdict(False, "$args", "mutation", "mutates" if ma is not None else "pure",
                               "mutates" if mb is not None else "pure", "one side mutates its input")
        return v

    def _cmp_errors(self, ea: dict, eb: dict) -> Verdict:
        ta, tb = canonical_error_type(ea), canonical_error_type(eb)
        if self.errors == "any":
            return Verdict(True)
        mapped = self.error_map.get(ta, self.error_map.get("*"))
        if mapped in ("*", tb) or ta == tb:
            return Verdict(True)
        return Verdict(False, "$", "err-type", "err:" + ta, "err:" + tb, f"{ta} vs {tb}")

    def _value_counts_as_error(self, v: Any) -> bool:
        if not self.error_values:
            return False
        k = kind(v)
        return (k == "nan" and "nan" in self.error_values) or (k == "null" and "null" in self.error_values) or (
            k == "undefined" and "undefined" in self.error_values) or (k == "inf" and "inf" in self.error_values)

    # ---------------------------------------------------------- values

    def compare(self, a: Any, b: Any, stats: Stats | None = None, path: str = "$") -> Verdict:
        for p in self.ignore:
            if p.fullmatch(path):
                return Verdict(True)
        ka, kb = kind(a), kind(b)
        if self.undefined_is_null:
            ka = "null" if ka == "undefined" else ka
            kb = "null" if kb == "undefined" else kb

        ea, eb = ka.startswith("err:"), kb.startswith("err:")
        if ea and eb:  # errors nested in a result (e.g. stateful op traces)
            v = self._cmp_errors(a.payload, b.payload)
            if not v.equal:
                v.path = path
            return v
        if ea or eb:
            if self._value_counts_as_error(b if ea else a):
                return Verdict(True)
            return Verdict(False, path, "err-vs-val" if ea else "val-vs-err", ka, kb, f"{_short(a)} vs {_short(b)}")
        if ka in ("num", "nan", "inf") and kb in ("num", "nan", "inf"):
            return self._cmp_num(a, b, path, stats)
        if ka != kb:
            dc = "nan-vs-num" if "nan" in (ka, kb) else "type"
            return Verdict(False, path, dc, ka, kb, f"{_short(a)} vs {_short(b)}")
        if ka in ("null", "undefined"):
            return Verdict(True)
        if ka in ("bool", "str", "bytes"):
            if a == b:
                return Verdict(True)
            return Verdict(False, path, "value", ka, kb, f"{_short(a)} vs {_short(b)}")
        if ka == "list":
            return self._cmp_list(list(a), list(b), path, stats)
        if ka == "set":
            return self._cmp_multiset(_items(a), _items(b), path, "set")
        if ka == "map":
            if isinstance(a, Tagged) or isinstance(b, Tagged):  # unhashable keys: compare as pairs
                return self._cmp_multiset(_pairs(a), _pairs(b), path, "map")
            return self._cmp_map(a, b, path, stats)
        if ka == "object":
            pa, pb = a.payload, b.payload
            if self.compare_class and pa.get("class") != pb.get("class"):
                return Verdict(False, path, "type", "object:" + str(pa.get("class")), "object:" + str(pb.get("class")))
            from .codec import decode

            return self._cmp_map(decode(pa.get("fields", {})), decode(pb.get("fields", {})), path, stats)
        if isinstance(a, Tagged) and isinstance(b, Tagged):
            if a == b:
                return Verdict(True)
            return Verdict(False, path, "value", ka, kb, f"{_short(a)} vs {_short(b)}")
        if a == b:
            return Verdict(True)
        return Verdict(False, path, "value", ka, kb, f"{_short(a)} vs {_short(b)}")

    def _cmp_num(self, a: Any, b: Any, path: str, stats: Stats | None) -> Verdict:
        if self.strict_types and type(a) is not type(b) and not (isinstance(a, bool) or isinstance(b, bool)):
            return Verdict(False, path, "type", type(a).__name__, type(b).__name__, f"{a!r} vs {b!r}")
        if isinstance(a, int) and isinstance(b, int):
            return Verdict(True) if a == b else Verdict(False, path, "value", "num", "num", f"{a} vs {b}")
        if self.exact and (isinstance(a, int) or isinstance(b, int)):
            # int vs integral float: compare exactly (2**60+1 is not 2**60 just because a double can't tell)
            i, f = (a, b) if isinstance(a, int) else (b, a)
            if isinstance(f, float) and math.isfinite(f) and f == int(f):
                if i == int(f):
                    return Verdict(True)
                return Verdict(False, path, "value", "num", "num", f"{a!r} vs {b!r}")
        fa, fb = _to_float(a), _to_float(b)
        if fa is None or fb is None:  # huge ints that don't fit a double
            return Verdict(True) if a == b else Verdict(False, path, "value", "num", "num", f"{a} vs {b}")
        na, nb = math.isnan(fa), math.isnan(fb)
        if na or nb:
            if na and nb and self.nan_equal:
                return Verdict(True)
            return Verdict(False, path, "nan-vs-num" if na != nb else "value", kind(fa), kind(fb), f"{_short(fa)} vs {_short(fb)}")
        if fa == fb:
            if fa == 0 and self.signed_zero and math.copysign(1, fa) != math.copysign(1, fb):
                return Verdict(False, path, "value", "num", "num", f"{_short(fa)} vs {_short(fb)}")
            if stats:
                stats.record_ulp(0)
            return Verdict(True)
        if math.isinf(fa) or math.isinf(fb):
            return Verdict(False, path, "value", kind(fa), kind(fb), f"{_short(fa)} vs {_short(fb)}")
        d = ulp_distance(fa, fb)
        if not self.exact:
            diff = abs(fa - fb)
            ok = (self.abs_tol and diff <= self.abs_tol) or (
                self.rel_tol and diff <= self.rel_tol * max(abs(fa), abs(fb))) or (self.ulp_tol and d <= self.ulp_tol)
            if ok:
                if stats:
                    stats.record_ulp(d)
                return Verdict(True, max_ulp=d)
        return Verdict(False, path, "value", "num", "num", f"{_short(fa)} vs {_short(fb)} ({d} ULP)")

    def _cmp_list(self, a: list, b: list, path: str, stats: Stats | None) -> Verdict:
        if any(p.fullmatch(path) for p in self.unordered):
            if len(a) != len(b):
                return Verdict(False, path, "length", "list", "list", f"len {len(a)} vs {len(b)} (unordered)")
            return self._cmp_multiset(a, b, path, "list")
        worst = 0
        for i in range(min(len(a), len(b))):
            v = self.compare(a[i], b[i], stats, f"{path}[{i}]")
            if not v.equal:
                if len(a) == len(b) and self._is_permutation(a, b):
                    return Verdict(False, path, "order", "list", "list", f"same elements, different order (first at [{i}])")
                return v
            worst = max(worst, v.max_ulp)
        if len(a) != len(b):
            return Verdict(False, path, "length", "list", "list", f"len {len(a)} vs {len(b)}")
        return Verdict(True, max_ulp=worst)

    def _cmp_multiset(self, a: list, b: list, path: str, k: str) -> Verdict:
        """Order-free match using this predicate's own element rules (tolerance, NaN, int/float)."""
        if len(a) != len(b):
            return Verdict(False, path, "length", k, k, f"size {len(a)} vs {len(b)}")
        if len(a) > 2000:  # quadratic matching is too slow; exact canonical comparison instead
            same = sorted(canonical_key(encode(x)) for x in a) == sorted(canonical_key(encode(x)) for x in b)
            return Verdict(True) if same else Verdict(False, path, "value", k, k, f"{k} contents differ")
        unmatched = list(range(len(b)))
        for x in a:
            for j in unmatched:
                if self.compare(x, b[j], None, path).equal:
                    unmatched.remove(j)
                    break
            else:
                return Verdict(False, path, "value", k, k, f"{_short(x)} has no counterpart on side B")
        return Verdict(True)

    def _is_permutation(self, a: list, b: list) -> bool:
        try:
            return sorted(canonical_key(encode(x)) for x in a) == sorted(canonical_key(encode(x)) for x in b)
        except Exception:
            return False

    def _cmp_map(self, a: dict, b: dict, path: str, stats: Stats | None) -> Verdict:
        keys = list(a.keys()) + [k for k in b.keys() if k not in a]
        worst = 0
        for k in keys:
            sub = f"{path}.{k}" if isinstance(k, str) and re.fullmatch(r"[A-Za-z_$][\w$]*", k) else f"{path}[{_short(k)}]"
            if k not in a or k not in b:
                present = a.get(k, b.get(k))
                if self.missing_is_undefined and present is UNDEFINED:
                    continue
                if any(p.fullmatch(sub) for p in self.ignore):
                    continue
                return Verdict(False, sub, "keys", "missing" if k not in a else kind(a[k]),
                               "missing" if k not in b else kind(b[k]), f"key {k!r} only on one side")
            v = self.compare(a[k], b[k], stats, sub)
            if not v.equal:
                return v
            worst = max(worst, v.max_ulp)
        return Verdict(True, max_ulp=worst)


def _items(v: Any) -> list:
    if isinstance(v, Tagged):
        from .codec import decode

        return [decode(x) for x in v.payload]
    return list(v)


def _pairs(v: Any) -> list:
    from .codec import decode

    if isinstance(v, Tagged):
        return [[decode(k), decode(x)] for k, x in v.payload]
    return [[k, x] for k, x in v.items()]


def _okind(o: dict) -> str:
    if o["status"] == "ok":
        return kind(o["value"])
    if o["status"] == "err":
        return "err:" + canonical_error_type(o["error"])
    return o["status"]


def _to_float(x: Any) -> float | None:
    try:
        return float(x)
    except OverflowError:
        return None


def _short(v: Any) -> str:
    from .codec import pretty

    return pretty(v, 80)


def _compile_path(p: str) -> re.Pattern:
    rx = re.escape(p).replace(r"\[\*\]", r"\[\d+\]").replace(r"\*", r"[^.\[]+")
    return re.compile(rx)
