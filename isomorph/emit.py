"""isomorph emit-tests: turn confirmed divergences into permanent regression
tests in both languages.

    isomorph emit-tests [--out REPORTDIR] --dest DIR [--truth a|b] [--pair NAME]

For every confirmed finding (findings.json status == "confirmed", using the
shrunk input and the shrunk observed outcomes) two files are written per pair:

    test_isomorph_<pair>.py       plain-assert tests for the Python-language side(s)
    <pair>.isomorph.test.mjs      node:test + node:assert tests for the Node-language side(s)

The generated files import the *real* targets (absolute roots from
runs/<pair>/spec.json), embed the input as codec-JSON, decode it with a small
inlined decoder and compare per the pair's predicate with a small inlined
comparator. They need neither isomorph nor any other dependency.

Honesty rule: this tool never decides which side is correct.

  * without --truth every test is SKIPPED, records both observed behaviours,
    and (if someone removes the skip) fails with "undecided" instead of
    passing vacuously;
  * with --truth a|b every test asserts that its target side produces the
    truth side's observed outcome. The side that already behaves that way
    passes; the other side fails until it is fixed.

Stateful pairs (input has "ops") are emitted as per-op trace assertions.
Anything whose values cannot be rebuilt standalone ($date, $repr, class
instances as inputs) is emitted as a clearly labelled skip with the repro
command rather than faked.
"""

from __future__ import annotations

import json
import os
import re
import sys

from . import codec
from . import spec as specmod
from .engine import dec_outcome, load_json
from .predicates import Predicate

# tags a standalone test cannot rebuild faithfully
_UNSUPPORTED_IN_INPUT = {"$date", "$repr", "$object"}
_UNSUPPORTED_IN_OUTCOME = {"$date", "$repr"}
_KNOWN_TAGS = {"$float", "$int", "$bigint", "$undefined", "$bytes", "$tuple", "$set", "$map", "$esc", "$error",
               "$object", "$date", "$repr"}


def _p(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# ------------------------------------------------------------------ helpers

def _ascii(s: str) -> str:
    """One ASCII line, safe inside a # or // comment (no U+2028 surprises)."""
    s = s.replace("\r", " ").replace("\n", " ")
    return s.encode("ascii", "backslashreplace").decode("ascii")


def _py_json(obj, indent=None) -> str:
    """A Python expression that evaluates to obj (JSON round-trip, exact floats)."""
    text = json.dumps(obj, ensure_ascii=True, allow_nan=False, indent=indent)
    if "'''" not in text and not text.endswith("'"):
        return "json.loads(r'''" + text + "''')"
    return "json.loads(" + json.dumps(text) + ")"


def _js_json(obj, indent=2) -> str:
    return json.dumps(obj, ensure_ascii=True, allow_nan=False, indent=indent)


def _tags(enc, out: set) -> None:
    """Collect codec tags used anywhere inside an encoded value."""
    if isinstance(enc, list):
        for x in enc:
            _tags(x, out)
    elif isinstance(enc, dict):
        if len(enc) == 1:
            (k, p), = enc.items()
            if k.startswith("$"):
                out.add(k)
                if k == "$esc" and isinstance(p, dict):
                    for x in p.values():
                        _tags(x, out)
                elif k in ("$tuple", "$set") and isinstance(p, list):
                    _tags(p, out)
                elif k == "$map" and isinstance(p, list):
                    for pair in p:
                        _tags(pair, out)
                elif k == "$object" and isinstance(p, dict):
                    _tags(p.get("fields"), out)
                return
        for x in enc.values():
            _tags(x, out)


def _outcome_tags(o: dict) -> set:
    s: set = set()
    if o.get("status") == "ok":
        _tags(o.get("value"), s)
    return s


def _outcome_text(o: dict) -> str:
    st = o.get("status")
    if st == "ok":
        return codec.pretty(codec.decode(o.get("value")), 160)
    if st == "err":
        e = o.get("error") or {}
        return "throws %s: %s" % (e.get("type"), str(e.get("message", ""))[:100])
    return str(st)


def _safe_name(s: str, keep: str = "_") -> str:
    return re.sub(r"[^A-Za-z0-9" + re.escape(keep) + "]", "_", s)


def _pred_cfg(spec: dict) -> dict:
    p = Predicate(spec.get("predicate"))
    return {"exact": p.exact, "abs": p.abs_tol, "rel": p.rel_tol, "ulp": p.ulp_tol, "nan_equal": bool(p.nan_equal),
            "signed_zero": bool(p.signed_zero), "strict_types": bool(p.strict_types),
            "undefined_is_null": bool(p.undefined_is_null), "missing_is_undefined": bool(p.missing_is_undefined),
            "compare_class": bool(p.compare_class), "errors": p.errors, "error_map": dict(p.error_map),
            "error_values": sorted(p.error_values),
            "unordered": [x.pattern for x in p.unordered], "ignore": [x.pattern for x in p.ignore]}


def _side_info(spec: dict, which: str) -> dict:
    cfg = specmod.side_config(spec, which)
    info = {"root": cfg["root"], "module": cfg["module"], "export": cfg.get("export") or "", "lang": cfg["lang"]}
    for k in ("result", "ints", "await"):
        if cfg.get(k) is not None:
            info[k] = cfg[k]
    return info


# ------------------------------------------------------------------ case building

def build_cases(spec: dict, findings: dict, out: str) -> list[dict]:
    """One dict per confirmed finding, sorted by signature (deterministic)."""
    cases = []
    for sig in sorted(findings):
        it = findings[sig]
        if it.get("status") != "confirmed":
            continue
        sh = it.get("shrunk") or {"input": it["example"]["input"], "a": it["example"]["a"],
                                  "b": it["example"]["b"], "detail": it["example"].get("detail", ""),
                                  "path": it.get("path", "$")}
        value = codec.decode(sh["input"])
        case = {"sig": sig, "diff_class": it.get("diff_class", ""), "path": sh.get("path") or it.get("path", "$"),
                "detail": sh.get("detail", ""), "input": sh["input"], "observed": {"a": sh["a"], "b": sh["b"]},
                "repro": it.get("repro"), "unsupported": None, "payload": {}}
        try:
            for which in ("a", "b"):
                case["payload"][which] = specmod.build_payload(spec, spec[which], value)
        except Exception as e:  # noqa: BLE001 - reported as a labelled skip, not hidden
            case["unsupported"] = "cannot rebuild the call from the input: %s" % e
        if not case["unsupported"]:
            bad = set()
            for which in ("a", "b"):
                _tags(case["payload"][which], bad)
            bad &= _UNSUPPORTED_IN_INPUT
            if bad:
                case["unsupported"] = "input uses %s, which a standalone test cannot rebuild" % ", ".join(sorted(bad))
        case["outcome_unsupported"] = {}
        for which in ("a", "b"):
            o = sh[which]
            bad = _outcome_tags(o) & _UNSUPPORTED_IN_OUTCOME
            if o.get("status") not in ("ok", "err"):
                case["outcome_unsupported"][which] = "observed outcome is %r" % o.get("status")
            elif bad:
                case["outcome_unsupported"][which] = "observed outcome uses %s" % ", ".join(sorted(bad))
        cases.append(case)
    return cases


def _reason_undecided(sig: str) -> str:
    return ("isomorph divergence %s: decide which side is correct, then rerun emit-tests --truth a|b" % sig)


def _skip_reason(case: dict, truth: str | None) -> str | None:
    """Why this case's tests must be skipped (None = live test)."""
    rerun = (case.get("repro") or "")
    cmd = "isomorph repro %s" % rerun if rerun else "isomorph run <spec> (see report)"
    if case["unsupported"]:
        return "isomorph divergence %s: %s; replay with: %s" % (case["sig"], case["unsupported"], cmd)
    if truth is None:
        return _reason_undecided(case["sig"])
    why = case["outcome_unsupported"].get(truth)
    if why:
        return "isomorph divergence %s: %s; replay with: %s" % (case["sig"], why, cmd)
    return None


# ------------------------------------------------------------------ header

def _header(prefix: str, pair: str, spec: dict, cases: list[dict], meta: dict, seed, truth, out: str) -> list[str]:
    L = []
    L.append("isomorph emit-tests -- GENERATED regression tests for pair %r. Regenerate, do not hand-edit." % pair)
    L.append("report dir: %s" % os.path.abspath(out))
    L.append("seed: %s" % seed)
    for w in ("a", "b"):
        m = (meta.get(w) or {})
        side = spec.get(w) or {}
        head = m.get("head")
        L.append("side %s: %s %s%s  commit: %s%s" % (
            w.upper(), specmod.side_config(spec, w)["root"], side.get("module", ""),
            ("::" + side["export"]) if side.get("export") else "", head or "unknown (no meta.json / not a git checkout)",
            "  (DIRTY)" if m.get("clean") is False else ""))
    L.append("predicate: %s" % Predicate(spec.get("predicate")).describe())
    if truth:
        L.append("truth: side %s -- every test asserts the outcome observed on side %s. The other side fails until fixed."
                 % (truth.upper(), truth.upper()))
    else:
        L.append("truth: UNDECIDED -- all tests are skipped. Decide which side is correct, then: "
                 "isomorph emit-tests --truth a|b")
    for c in cases:
        L.append("")
        L.append("divergence %s  %s at %s: %s" % (c["sig"], c["diff_class"], c["path"], c["detail"]))
        L.append("  repro: %s" % (c.get("repro") or "(none recorded)"))
        L.append("  input: %s" % json.dumps(c["input"], ensure_ascii=True)[:300])
        L.append("  observed A: %s" % _outcome_text(c["observed"]["a"]))
        L.append("  observed B: %s" % _outcome_text(c["observed"]["b"]))
    return [prefix + " " + _ascii(x) if x else prefix for x in L]


# ------------------------------------------------------------------ python file

_PY_RUNTIME = r'''
import base64
import importlib
import importlib.util
import inspect
import json
import math
import os
import re
import struct
import sys

try:
    import pytest

    def _skip(reason):
        return pytest.mark.skip(reason=reason)
except ImportError:  # pragma: no cover
    import unittest

    def _skip(reason):
        return unittest.skip(reason)


class _Undefined(object):
    def __repr__(self):
        return "undefined"


UNDEFINED = _Undefined()


class _Err(object):
    def __init__(self, type_, message=""):
        self.type = type_
        self.message = message

    def __repr__(self):
        return "<throws %s: %s>" % (self.type, self.message)


class _Obj(object):
    def __init__(self, cls, fields):
        self.cls = cls
        self.fields = fields


_FLOATS = {"nan": math.nan, "inf": math.inf, "-inf": -math.inf, "-0": -0.0}


def decode(v):
    """codec-JSON -> Python. Unknown tags are left as plain dicts."""
    if isinstance(v, list):
        return [decode(x) for x in v]
    if not isinstance(v, dict):
        return v
    if len(v) == 1:
        (k, p), = v.items()
        if k.startswith("$"):
            if k == "$float":
                return _FLOATS[p]
            if k in ("$int", "$bigint"):
                return int(p)
            if k == "$undefined":
                return UNDEFINED
            if k == "$bytes":
                return base64.b64decode(p)
            if k == "$tuple":
                return tuple(decode(x) for x in p)
            if k == "$set":
                items = [decode(x) for x in p]
                try:
                    return frozenset(items)
                except TypeError:
                    return items
            if k == "$map":
                pairs = [(decode(a), decode(b)) for a, b in p]
                try:
                    return dict(pairs)
                except TypeError:
                    return pairs
            if k == "$esc":
                return dict((kk, decode(x)) for kk, x in p.items())
            if k == "$error":
                return _Err(p.get("type", "Error"), p.get("message", ""))
            if k == "$object":
                return _Obj(p.get("class"), decode(p.get("fields", {})))
            return v
    return dict((k, decode(x)) for k, x in v.items())


# ---- comparison (mirrors the pair's predicate; returns None or a mismatch text)

_IGNORE = [re.compile(p) for p in PRED["ignore"]]
_UNORDERED = [re.compile(p) for p in PRED["unordered"]]
_EV = set(PRED["error_values"])
_NUMK = ("num", "nan", "inf")


def _show(v, limit=120):
    s = repr(v)
    return s if len(s) <= limit else s[:limit - 3] + "..."


def _canon_err(e):
    if e.type in ("RecursionError", "StackOverflow") or (
            e.type == "RangeError" and re.search("Maximum call stack", e.message or "", re.I)):
        return "StackOverflow"
    return e.type


def _kind(v):
    if v is UNDEFINED:
        return "undefined"
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, float):
        if v != v:
            return "nan"
        if v in (math.inf, -math.inf):
            return "inf"
        return "num"
    if isinstance(v, int):
        return "num"
    if isinstance(v, str):
        return "str"
    if isinstance(v, _Err):
        return "err:" + _canon_err(v)
    if isinstance(v, _Obj):
        return "object"
    if isinstance(v, (bytes, bytearray)):
        return "bytes"
    if isinstance(v, tuple) and hasattr(v, "_fields"):
        return "object"
    if isinstance(v, (list, tuple)):
        return "list"
    if isinstance(v, (set, frozenset)):
        return "set"
    if isinstance(v, dict):
        return "map"
    if callable(v):
        return "repr"
    if hasattr(v, "__dict__") or hasattr(v, "__slots__"):
        return "object"
    return type(v).__name__


def _fields(v):
    if isinstance(v, _Obj):
        return v.fields
    if hasattr(v, "_asdict"):
        return dict(v._asdict())
    if hasattr(v, "__dict__"):
        return dict((k, x) for k, x in vars(v).items() if not k.startswith("_"))
    return dict((k, getattr(v, k)) for k in v.__slots__ if not k.startswith("_") and hasattr(v, k))


def _counts_as_error(v):
    k = _kind(v)
    return k in _EV and k in ("nan", "null", "undefined", "inf")


def _ulp(a, b):
    def ordered(x):
        i = struct.unpack("<q", struct.pack("<d", x))[0]
        return i if i >= 0 else -(i & 0x7FFFFFFFFFFFFFFF)
    return abs(ordered(a) - ordered(b))


def _mis(path, a, b, why=None):
    return "%s: %s" % (path, why or ("%s vs %s" % (_show(a), _show(b))))


def _cmp(a, b, path="$"):
    """a is side A's value, b is side B's value."""
    for rx in _IGNORE:
        if rx.fullmatch(path):
            return None
    ka, kb = _kind(a), _kind(b)
    if PRED["undefined_is_null"]:
        ka = "null" if ka == "undefined" else ka
        kb = "null" if kb == "undefined" else kb
    ea, eb = ka.startswith("err:"), kb.startswith("err:")
    if ea and eb:
        if PRED["errors"] == "any":
            return None
        ta, tb = _canon_err(a), _canon_err(b)
        mapped = PRED["error_map"].get(ta, PRED["error_map"].get("*"))
        if mapped in ("*", tb) or ta == tb:
            return None
        return _mis(path, a, b, "error types %s vs %s" % (ta, tb))
    if ea or eb:
        if _counts_as_error(b if ea else a):
            return None
        return _mis(path, a, b, "one side throws, the other returns: %s vs %s" % (_show(a), _show(b)))
    if ka in _NUMK and kb in _NUMK:
        return _cmp_num(a, b, path)
    if ka != kb:
        return _mis(path, a, b, "%s vs %s: %s vs %s" % (ka, kb, _show(a), _show(b)))
    if ka in ("null", "undefined"):
        return None
    if ka in ("bool", "str", "bytes"):
        return None if a == b else _mis(path, a, b)
    if ka == "list":
        return _cmp_list(list(a), list(b), path)
    if ka == "set":
        return _cmp_unordered(list(a), list(b), path)
    if ka == "map":
        return _cmp_map(a, b, path)
    if ka == "object":
        if PRED["compare_class"]:
            ca = a.cls if isinstance(a, _Obj) else type(a).__name__
            cb = b.cls if isinstance(b, _Obj) else type(b).__name__
            if ca != cb:
                return _mis(path, a, b, "class %s vs %s" % (ca, cb))
        return _cmp_map(_fields(a), _fields(b), path)
    return None if a == b else _mis(path, a, b)


def _cmp_num(a, b, path):
    if PRED["strict_types"] and type(a) is not type(b) and not (isinstance(a, bool) or isinstance(b, bool)):
        return _mis(path, a, b, "types %s vs %s" % (type(a).__name__, type(b).__name__))
    if isinstance(a, int) and isinstance(b, int):
        return None if a == b else _mis(path, a, b)
    try:
        fa, fb = float(a), float(b)
    except OverflowError:
        return None if a == b else _mis(path, a, b)
    na, nb = fa != fa, fb != fb
    if na or nb:
        if na and nb and PRED["nan_equal"]:
            return None
        return _mis(path, fa, fb)
    if fa == fb:
        if fa == 0 and PRED["signed_zero"] and math.copysign(1, fa) != math.copysign(1, fb):
            return _mis(path, fa, fb)
        return None
    if math.isinf(fa) or math.isinf(fb):
        return _mis(path, fa, fb)
    if not PRED["exact"]:
        diff = abs(fa - fb)
        d = _ulp(fa, fb)
        if ((PRED["abs"] and diff <= PRED["abs"])
                or (PRED["rel"] and diff <= PRED["rel"] * max(abs(fa), abs(fb)))
                or (PRED["ulp"] and d <= PRED["ulp"])):
            return None
    return _mis(path, fa, fb, "%s vs %s (%d ULP)" % (_show(fa), _show(fb), _ulp(fa, fb)))


def _cmp_unordered(a, b, path):
    if len(a) != len(b):
        return _mis(path, a, b, "length %d vs %d (unordered)" % (len(a), len(b)))
    used = [False] * len(b)
    for x in a:
        for j, y in enumerate(b):
            if not used[j] and _cmp(x, y, path) is None:
                used[j] = True
                break
        else:
            return _mis(path, a, b, "unordered contents differ (no match for %s)" % _show(x))
    return None


def _cmp_list(a, b, path):
    if any(rx.fullmatch(path) for rx in _UNORDERED):
        return _cmp_unordered(a, b, path)
    for i in range(min(len(a), len(b))):
        r = _cmp(a[i], b[i], "%s[%d]" % (path, i))
        if r is not None:
            return r
    if len(a) != len(b):
        return _mis(path, a, b, "length %d vs %d" % (len(a), len(b)))
    return None


def _cmp_map(a, b, path):
    keys = list(a.keys()) + [k for k in b.keys() if k not in a]
    for k in keys:
        if isinstance(k, str) and re.match(r"^[A-Za-z_$][\w$]*$", k):
            sub = "%s.%s" % (path, k)
        else:
            sub = "%s[%s]" % (path, _show(k, 40))
        if k not in a or k not in b:
            present = a.get(k, b.get(k))
            if PRED["missing_is_undefined"] and present is UNDEFINED:
                continue
            if any(rx.fullmatch(sub) for rx in _IGNORE):
                continue
            return _mis(sub, a.get(k), b.get(k), "key %s only on one side" % _show(k, 40))
        r = _cmp(a[k], b[k], sub)
        if r is not None:
            return r
    return None


# ---- running the real target

_LOADED = {}


def _load(cfg):
    key = (cfg["root"], cfg["module"], cfg.get("export", ""))
    if key in _LOADED:
        return _LOADED[key]
    root = os.path.abspath(cfg["root"])
    ref = cfg["module"]
    if ref.endswith(".py") or "/" in ref or os.sep in ref:
        path = os.path.join(root, ref)
        for p in (root, os.path.dirname(path)):
            if p not in sys.path:
                sys.path.insert(0, p)
        name = "_isomorph_target_" + os.path.splitext(os.path.basename(path))[0]
        mspec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(mspec)
        sys.modules[name] = mod
        mspec.loader.exec_module(mod)
    else:
        if root not in sys.path:
            sys.path.insert(0, root)
        mod = importlib.import_module(ref)
    obj = mod
    for part in (cfg.get("export") or "").split("."):
        if part:
            obj = getattr(obj, part)
    _LOADED[key] = obj
    return obj


def _extract(path, value):
    if not path:
        return value
    cur = value
    for part in str(path).split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif (isinstance(cur, (list, tuple)) and not hasattr(cur, "_fields")
              and part.lstrip("-").isdigit() and -len(cur) <= int(part) < len(cur)):
            cur = cur[int(part)]
        elif _kind(cur) == "object":
            f = _fields(cur)
            if part not in f:
                return UNDEFINED
            cur = f[part]
        else:
            return UNDEFINED
    return cur


def _err_of(e):
    return _Err(type(e).__name__, str(e)[:500])


def _run_ops(target, payload):
    ctor = decode(payload.get("ctor") or [])
    try:
        inst = target(*ctor)
    except Exception as e:
        return [_err_of(e)]
    results = []
    for name, raw in payload["ops"]:
        try:
            results.append(getattr(inst, name)(*decode(raw or [])))
        except Exception as e:
            results.append(_err_of(e))
    return results


def _run(case, side):
    """Run one side's real target on the case input; the outcome is a value or an _Err."""
    cfg = SIDES[side]
    target = _load(cfg)  # import failures must fail the test, never read as 'threw'
    payload = case["payload"][side]
    try:
        if "ops" in payload:
            value = _run_ops(target, payload)
        else:
            args = decode(payload.get("args") or [])
            kwargs = decode(payload.get("kwargs") or {})
            value = target(*args, **kwargs)
            if inspect.isawaitable(value):
                import asyncio

                async def _aw(v):
                    return await v
                value = asyncio.run(_aw(value))
        return _extract(cfg.get("result"), value)
    except Exception as e:
        return _err_of(e)


def _expected(case, side):
    o = case["observed"][side]
    if o["status"] == "err":
        return _Err(o["error"].get("type", "Error"), o["error"].get("message", ""))
    return decode(o["value"])


def _assert_truth(case, subject, truth):
    got = _run(case, subject)
    want = _expected(case, truth)
    a, b = (got, want) if subject == "a" else (want, got)
    why = _cmp(a, b)
    assert why is None, (
        "isomorph divergence %s: side %s still differs from truth side %s. %s\n  expected (side %s): %s\n  got (side %s): %s"
        % (case["sig"], subject.upper(), truth.upper(), why, truth.upper(), _show(want, 300), subject.upper(),
           _show(got, 300)))


def _undecided(case, subject):
    """Runs the real target so the recorded behaviour is current, then fails: truth was never chosen."""
    got = _run(case, subject)
    raise AssertionError("isomorph divergence %s: truth undecided (side %s returned %s). Run emit-tests --truth a|b."
                         % (case["sig"], subject.upper(), _show(got, 200)))
'''


def _py_file(pair: str, spec: dict, cases: list[dict], meta: dict, seed, truth, out: str) -> tuple[str, int]:
    sides = {w: _side_info(spec, w) for w in ("a", "b")}
    L = _header("#", pair, spec, cases, meta, seed, truth, out)
    imports, rest = _PY_RUNTIME.split("class _Undefined", 1)
    L.append(imports.strip())
    L.append("")
    L.append("PAIR = %r" % pair)
    L.append("SIDES = " + _py_json(sides, indent=1))
    L.append("PRED = " + _py_json(_pred_cfg(spec), indent=1))
    # PRED/SIDES must exist before the runtime builds its regex tables
    L.append("")
    L.append("")
    L.append("class _Undefined" + rest)
    names = []
    tests = []
    for c in cases:
        cname = "CASE_" + c["sig"]
        data = {"sig": c["sig"], "diff_class": c["diff_class"], "path": c["path"],
                "payload": c["payload"], "observed": c["observed"]}
        if c["unsupported"]:
            data["payload"] = {}
        L.append("")
        L.append(cname + " = " + _py_json(data, indent=1))
        for side in ("a", "b"):
            if sides[side]["lang"] != "python":
                continue
            fn = "test_%s_%s_side_%s" % (_safe_name(pair), c["sig"], side)
            names.append(fn)
            reason = _skip_reason(c, truth)
            T = []
            if reason:
                T.append("@_skip(%s)" % json.dumps(reason))
            T.append("def %s():" % fn)
            if c["unsupported"]:
                T.append("    raise AssertionError(%s)" % json.dumps(reason))
            elif truth is None:
                T.append("    _undecided(%s, %r)" % (cname, side))
            else:
                T.append("    _assert_truth(%s, %r, %r)" % (cname, side, truth))
            tests.append("\n".join(T))
    L.append("")
    for t in tests:
        L.append("")
        L.append(t)
    L.append("")
    return "\n".join(L), len(tests)


# ------------------------------------------------------------------ node file

_JS_RUNTIME = r'''
import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { inspect } from "node:util";

class IsoErr {
  constructor(type, message) {
    this.type = type;
    this.message = message;
  }
}
class IsoObj {
  constructor(cls, fields) {
    this.cls = cls;
    this.fields = fields;
  }
}

// codec-JSON -> JS (same tags as the isomorph workers; unknown tags stay plain objects)
function decode(v, ints) {
  if (Array.isArray(v)) return v.map((x) => decode(x, ints));
  if (!v || typeof v !== "object") return v;
  const keys = Object.keys(v);
  if (keys.length === 1 && keys[0].startsWith("$")) {
    const p = v[keys[0]];
    switch (keys[0]) {
      case "$float":
        return { nan: NaN, inf: Infinity, "-inf": -Infinity, "-0": -0 }[p];
      case "$int":
        return ints === "bigint" ? BigInt(p) : Number(p);
      case "$bigint":
        return BigInt(p);
      case "$undefined":
        return undefined;
      case "$bytes":
        return new Uint8Array(Buffer.from(p, "base64"));
      case "$tuple":
        return p.map((x) => decode(x, ints));
      case "$set":
        return new Set(p.map((x) => decode(x, ints)));
      case "$map":
        return new Map(p.map(([a, b]) => [decode(a, ints), decode(b, ints)]));
      case "$esc": {
        const o = {};
        for (const k of Object.keys(p)) o[k] = decode(p[k], ints);
        return o;
      }
      case "$error":
        return new IsoErr(p.type || "Error", p.message || "");
      case "$object":
        return new IsoObj(p.class, decode(p.fields || {}, ints));
      default:
        return v;
    }
  }
  const o = {};
  for (const k of keys) o[k] = decode(v[k], ints);
  return o;
}

// ---- comparison (mirrors the pair's predicate; returns null or a mismatch text)
const IGNORE = PRED.ignore.map((p) => new RegExp("^(?:" + p + ")$"));
const UNORDERED = PRED.unordered.map((p) => new RegExp("^(?:" + p + ")$"));
const EV = new Set(PRED.error_values);

function show(v, limit = 120) {
  const s = inspect(v, { depth: 4, breakLength: Infinity });
  return s.length <= limit ? s : s.slice(0, limit - 3) + "...";
}
function errOf(v) {
  if (v instanceof IsoErr) return v;
  if (v instanceof Error) return new IsoErr(v.name || v.constructor?.name || "Error", String(v.message ?? ""));
  return null;
}
function canonErr(e) {
  if (e.type === "RecursionError" || e.type === "StackOverflow" || (e.type === "RangeError" && /Maximum call stack/i.test(e.message || "")))
    return "StackOverflow";
  return e.type;
}
function kind(v) {
  if (v === undefined) return "undefined";
  if (v === null) return "null";
  if (typeof v === "boolean") return "bool";
  if (typeof v === "number") return Number.isNaN(v) ? "nan" : Number.isFinite(v) ? "num" : "inf";
  if (typeof v === "bigint") return "num";
  if (typeof v === "string") return "str";
  if (typeof v === "function" || typeof v === "symbol") return "repr";
  const e = errOf(v);
  if (e) return "err:" + canonErr(e);
  if (v instanceof IsoObj) return "object";
  if (v instanceof Uint8Array) return "bytes";
  if (ArrayBuffer.isView(v) || Array.isArray(v)) return "list";
  if (v instanceof Set) return "set";
  if (v instanceof Map) return "map";
  if (v instanceof Date) return "date";
  const proto = Object.getPrototypeOf(v);
  return proto === Object.prototype || proto === null ? "map" : "object";
}
function countsAsError(v) {
  const k = kind(v);
  return EV.has(k) && (k === "nan" || k === "null" || k === "undefined" || k === "inf");
}
function mis(p, a, b, why) {
  return p + ": " + (why || show(a) + " vs " + show(b));
}
function entries(v) {
  if (v instanceof Map) return [...v.entries()];
  if (v instanceof IsoObj) return Object.entries(v.fields);
  return Object.entries(v);
}
function ckey(k) {
  return typeof k === "string" ? "s:" + k : "j:" + show(k, 200);
}
const _f = new Float64Array(1);
const _i = new BigInt64Array(_f.buffer);
function ordered(x) {
  _f[0] = x;
  const i = _i[0];
  return i >= 0n ? i : -(i & 0x7fffffffffffffffn);
}
function ulp(a, b) {
  const d = ordered(a) - ordered(b);
  return d < 0n ? -d : d;
}

function cmp(a, b, p = "$") {
  for (const rx of IGNORE) if (rx.test(p)) return null;
  let ka = kind(a);
  let kb = kind(b);
  if (PRED.undefined_is_null) {
    if (ka === "undefined") ka = "null";
    if (kb === "undefined") kb = "null";
  }
  const ea = ka.startsWith("err:");
  const eb = kb.startsWith("err:");
  if (ea && eb) {
    if (PRED.errors === "any") return null;
    const ta = canonErr(errOf(a));
    const tb = canonErr(errOf(b));
    const mapped = PRED.error_map[ta] ?? PRED.error_map["*"];
    if (mapped === "*" || mapped === tb || ta === tb) return null;
    return mis(p, a, b, "error types " + ta + " vs " + tb);
  }
  if (ea || eb) {
    if (countsAsError(ea ? b : a)) return null;
    return mis(p, a, b, "one side throws, the other returns: " + show(a) + " vs " + show(b));
  }
  const num = ["num", "nan", "inf"];
  if (num.includes(ka) && num.includes(kb)) return cmpNum(a, b, p);
  if (ka !== kb) return mis(p, a, b, ka + " vs " + kb + ": " + show(a) + " vs " + show(b));
  if (ka === "null" || ka === "undefined") return null;
  if (ka === "bool" || ka === "str") return a === b ? null : mis(p, a, b);
  if (ka === "bytes") return Buffer.compare(a, b) === 0 ? null : mis(p, a, b);
  if (ka === "list") return cmpList(Array.from(a), Array.from(b), p);
  if (ka === "set") return cmpUnordered([...a], [...b], p);
  if (ka === "map") return cmpMap(a, b, p);
  if (ka === "object") {
    if (PRED.compare_class) {
      const ca = a instanceof IsoObj ? a.cls : a.constructor?.name;
      const cb = b instanceof IsoObj ? b.cls : b.constructor?.name;
      if (ca !== cb) return mis(p, a, b, "class " + ca + " vs " + cb);
    }
    return cmpMap(a, b, p);
  }
  return Object.is(a, b) || show(a, 1e6) === show(b, 1e6) ? null : mis(p, a, b);
}
function cmpNum(a, b, p) {
  if (typeof a === "bigint" && typeof b === "bigint") return a === b ? null : mis(p, a, b);
  const fa = Number(a);
  const fb = Number(b);
  const na = Number.isNaN(fa);
  const nb = Number.isNaN(fb);
  if (na || nb) return na && nb && PRED.nan_equal ? null : mis(p, fa, fb);
  if (fa === fb) {
    if (fa === 0 && PRED.signed_zero && 1 / fa < 0 !== 1 / fb < 0) return mis(p, fa, fb);
    return null;
  }
  if (!Number.isFinite(fa) || !Number.isFinite(fb)) return mis(p, fa, fb);
  const d = ulp(fa, fb);
  if (!PRED.exact) {
    const diff = Math.abs(fa - fb);
    if ((PRED.abs && diff <= PRED.abs) || (PRED.rel && diff <= PRED.rel * Math.max(Math.abs(fa), Math.abs(fb))) || (PRED.ulp && d <= BigInt(PRED.ulp)))
      return null;
  }
  return mis(p, fa, fb, show(fa) + " vs " + show(fb) + " (" + d + " ULP)");
}
function cmpUnordered(a, b, p) {
  if (a.length !== b.length) return mis(p, a, b, "length " + a.length + " vs " + b.length + " (unordered)");
  const used = new Array(b.length).fill(false);
  for (const x of a) {
    const j = b.findIndex((y, idx) => !used[idx] && cmp(x, y, p) === null);
    if (j < 0) return mis(p, a, b, "unordered contents differ (no match for " + show(x) + ")");
    used[j] = true;
  }
  return null;
}
function cmpList(a, b, p) {
  if (UNORDERED.some((rx) => rx.test(p))) return cmpUnordered(a, b, p);
  for (let i = 0; i < Math.min(a.length, b.length); i++) {
    const r = cmp(a[i], b[i], p + "[" + i + "]");
    if (r !== null) return r;
  }
  return a.length === b.length ? null : mis(p, a, b, "length " + a.length + " vs " + b.length);
}
function cmpMap(a, b, p) {
  const ma = new Map(entries(a).map(([k, v]) => [ckey(k), [k, v]]));
  const mb = new Map(entries(b).map(([k, v]) => [ckey(k), [k, v]]));
  const keys = [...ma.keys(), ...[...mb.keys()].filter((k) => !ma.has(k))];
  for (const ck of keys) {
    const k = (ma.get(ck) || mb.get(ck))[0];
    const sub = typeof k === "string" && /^[A-Za-z_$][\w$]*$/.test(k) ? p + "." + k : p + "[" + show(k, 40) + "]";
    if (!ma.has(ck) || !mb.has(ck)) {
      const present = (ma.get(ck) || mb.get(ck))[1];
      if (PRED.missing_is_undefined && present === undefined) continue;
      if (IGNORE.some((rx) => rx.test(sub))) continue;
      return mis(sub, undefined, undefined, "key " + show(k, 40) + " only on one side");
    }
    const r = cmp(ma.get(ck)[1], mb.get(ck)[1], sub);
    if (r !== null) return r;
  }
  return null;
}

// ---- running the real target
const LOADED = new Map();
function getPath(obj, dotted) {
  if (!dotted) return obj;
  let cur = obj;
  for (const part of dotted.split(".")) {
    if (cur == null) throw new Error("export path " + dotted + " not found at " + part);
    cur = cur[part];
  }
  return cur;
}
async function load(cfg) {
  const key = cfg.root + "\u0000" + cfg.module + "\u0000" + cfg.export;
  if (LOADED.has(key)) return LOADED.get(key);
  const file = path.resolve(cfg.root || ".", cfg.module);
  let mod;
  if (/\.cjs$/.test(file)) {
    mod = createRequire(import.meta.url)(file);
  } else {
    try {
      mod = await import(pathToFileURL(file).href);
    } catch (e) {
      if (e && /require is not defined|module is not defined|exports is not defined/.test(String(e.message))) {
        mod = createRequire(import.meta.url)(file);
      } else throw e;
    }
  }
  for (const c of [mod, mod && mod.default]) {
    if (c == null) continue;
    try {
      const t = getPath(c, cfg.export);
      if (t !== undefined) {
        LOADED.set(key, t);
        return t;
      }
    } catch {}
  }
  throw new Error("export '" + cfg.export + "' not found in " + cfg.module);
}
function extract(p, value) {
  if (!p) return value;
  let cur = value;
  for (const part of String(p).split(".")) {
    if (Array.isArray(cur)) {
      const n = /^-?\d+$/.test(part) ? Number(part) : NaN;
      if (Number.isInteger(n) && n >= -cur.length && n < cur.length) cur = cur[n < 0 ? cur.length + n : n];
      else return undefined;
    } else if (cur instanceof Map) {
      if (cur.has(part)) cur = cur.get(part);
      else return undefined;
    } else if (cur !== null && typeof cur === "object" && Object.prototype.hasOwnProperty.call(cur, part)) {
      cur = cur[part];
    } else return undefined;
  }
  return cur;
}
function thrown(e) {
  const x = errOf(e);
  if (x) return x;
  let msg;
  try {
    msg = JSON.stringify(e);
  } catch {
    msg = String(e);
  }
  return new IsoErr("Thrown", msg);
}
function isClass(f) {
  return typeof f === "function" && /^class[\s{]/.test(Function.prototype.toString.call(f));
}
async function runOps(target, payload, ints) {
  let inst;
  try {
    const ctor = (payload.ctor || []).map((a) => decode(a, ints));
    inst = isClass(target) ? new target(...ctor) : target(...ctor);
  } catch (e) {
    return [thrown(e)];
  }
  const results = [];
  for (const [name, raw] of payload.ops) {
    try {
      const fn = inst[name];
      if (typeof fn !== "function") throw new TypeError("no method " + name);
      let v = fn.apply(inst, (raw || []).map((a) => decode(a, ints)));
      if (v && typeof v.then === "function") v = await v;
      results.push(v);
    } catch (e) {
      results.push(thrown(e));
    }
  }
  return results;
}
// the outcome of one side is a value, or an IsoErr if it threw
async function run(c, side) {
  const cfg = SIDES[side];
  const target = await load(cfg); // import failures must fail the test, never read as 'threw'
  const payload = c.payload[side];
  const ints = cfg.ints || "number";
  try {
    let value;
    if (payload.ops) {
      value = await runOps(target, payload, ints);
    } else {
      const args = (payload.args || []).map((a) => decode(a, ints));
      value = target.apply(null, args);
      if (value && typeof value.then === "function" && cfg.await !== false) value = await value;
    }
    return extract(cfg.result, value);
  } catch (e) {
    return thrown(e);
  }
}
function expected(c, side) {
  const o = c.observed[side];
  if (o.status === "err") return new IsoErr(o.error.type || "Error", o.error.message || "");
  return decode(o.value, "bigint");
}
async function assertTruth(c, subject, truth) {
  const got = await run(c, subject);
  const want = expected(c, truth);
  const [a, b] = subject === "a" ? [got, want] : [want, got];
  const why = cmp(a, b);
  assert.ok(
    why === null,
    "isomorph divergence " + c.sig + ": side " + subject.toUpperCase() + " still differs from truth side " + truth.toUpperCase() + ". " + why +
      "\n  expected (side " + truth.toUpperCase() + "): " + show(want, 300) + "\n  got (side " + subject.toUpperCase() + "): " + show(got, 300),
  );
}
async function undecided(c, subject) {
  const got = await run(c, subject); // runs the real target, then fails: truth was never chosen
  assert.fail("isomorph divergence " + c.sig + ": truth undecided (side " + subject.toUpperCase() + " returned " + show(got, 200) + "). Run emit-tests --truth a|b.");
}
'''


def _mjs_file(pair: str, spec: dict, cases: list[dict], meta: dict, seed, truth, out: str) -> tuple[str, int]:
    sides = {w: _side_info(spec, w) for w in ("a", "b")}
    L = _header("//", pair, spec, cases, meta, seed, truth, out)
    L.append("")
    # PRED / SIDES are declared before the runtime that reads them (const, module scope)
    L.append("const PAIR = %s;" % json.dumps(pair))
    L.append("const SIDES = " + _js_json(sides) + ";")
    L.append("const PRED = " + _js_json(_pred_cfg(spec)) + ";")
    imports, rest = _JS_RUNTIME.split("class IsoErr", 1)
    L.append(imports.strip())
    L.append("")
    L.append("class IsoErr" + rest)
    tests = []
    for c in cases:
        cname = "CASE_" + c["sig"]
        data = {"sig": c["sig"], "diff_class": c["diff_class"], "path": c["path"],
                "payload": {} if c["unsupported"] else c["payload"], "observed": c["observed"]}
        L.append("")
        L.append("const " + cname + " = " + _js_json(data) + ";")
        for side in ("a", "b"):
            if sides[side]["lang"] != "node":
                continue
            reason = _skip_reason(c, truth)
            name = "%s %s: side %s vs truth %s" % (pair, c["sig"], side.upper(), (truth or "?").upper())
            opts = "{ skip: %s }, " % json.dumps(reason) if reason else ""
            if c["unsupported"]:
                tail = 'assert.fail(%s);' % json.dumps(reason)
            elif truth is None:
                tail = "await undecided(%s, %s);" % (cname, json.dumps(side))
            else:
                tail = "await assertTruth(%s, %s, %s);" % (cname, json.dumps(side), json.dumps(truth))
            tests.append("test(%s, %sasync () => {\n  %s\n});" % (json.dumps(name), opts, tail))
    for t in tests:
        L.append("")
        L.append(t)
    L.append("")
    return "\n".join(L), len(tests)


# ------------------------------------------------------------------ command

def emit_for_report(out: str, dest: str, truth: str | None = None, only_pair: str | None = None) -> list[dict]:
    """Write the files; returns [{pair, files:[...], tests:int, confirmed:int}]."""
    root = os.path.join(out, "runs")
    if not os.path.isdir(root):
        raise FileNotFoundError("no runs/ directory under %s (run `isomorph run` first)" % out)
    meta = load_json(os.path.join(out, "meta.json"), {}) or {}
    names = sorted(d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d)))
    if only_pair:
        if only_pair not in names:
            raise KeyError("pair %r not found in %s (have: %s)" % (only_pair, out, ", ".join(names) or "none"))
        names = [only_pair]
    results = []
    for name in names:
        d = os.path.join(root, name)
        spec = load_json(os.path.join(d, "spec.json"))
        findings = load_json(os.path.join(d, "findings.json"), {}) or {}
        if not spec:
            continue
        cases = build_cases(spec, findings, out)
        res = {"pair": name, "files": [], "tests": 0, "confirmed": len(cases)}
        if cases:
            seed = meta.get("seed") or (load_json(os.path.join(d, "manifest.json"), {}) or {}).get("seed") or "unknown"
            os.makedirs(dest, exist_ok=True)
            langs = {specmod.side_config(spec, w)["lang"] for w in ("a", "b")}
            if "python" in langs:
                text, n = _py_file(name, spec, cases, meta, seed, truth, out)
                path = os.path.join(dest, "test_isomorph_%s.py" % _safe_name(name, "_-"))
                _write(path, text)
                res["files"].append(path)
                res["tests"] += n
            if "node" in langs:
                text, n = _mjs_file(name, spec, cases, meta, seed, truth, out)
                path = os.path.join(dest, "%s.isomorph.test.mjs" % _safe_name(name, "_-"))
                _write(path, text)
                res["files"].append(path)
                res["tests"] += n
        results.append(res)
    return results


def _write(path: str, text: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def cmd_emit_tests(a) -> int:
    try:
        results = emit_for_report(a.out, a.dest, a.truth, a.pair)
    except (FileNotFoundError, KeyError) as e:
        _p("emit-tests: %s" % e)
        return 3
    total = 0
    for r in results:
        if not r["confirmed"]:
            _p("%s: no confirmed divergences; nothing emitted" % r["pair"])
            continue
        total += r["tests"]
        for f in r["files"]:
            print(f)
        _p("%s: %d confirmed divergence(s) -> %d test(s)%s" % (
            r["pair"], r["confirmed"], r["tests"],
            "" if a.truth else " (all SKIPPED: truth undecided; rerun with --truth a|b)"))
    if not total:
        _p("emit-tests: no tests written")
    return 0


def register(sub, common) -> None:
    p = sub.add_parser("emit-tests", help="turn confirmed divergences into regression tests (pytest + node:test)")
    p.add_argument("--dest", required=True, help="directory to write the test files into")
    p.add_argument("--truth", choices=["a", "b"], default=None,
                   help="which side is correct; omit and every test is skipped (the tool never guesses)")
    p.add_argument("--pair", default=None, help="only this pair")
    common(p, seed=False)
    p.set_defaults(fn=cmd_emit_tests)
