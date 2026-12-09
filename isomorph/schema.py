"""Input schema DSL: generation, edge pools, exhaustive enumeration,
mutation, shrink candidates and feature extraction.

A schema is a JSON object with a "type":

  {"type": "int", "min": -10, "max": 10}
  {"type": "float", "min": -1e6, "max": 1e6, "nan": true, "inf": true, "neg_zero": true}
  {"type": "bool"}
  {"type": "null"}
  {"type": "const", "value": 3}
  {"type": "enum", "values": ["a", "b"]}
  {"type": "str", "min_len": 0, "max_len": 12, "alphabet": "abc"}   (alphabet optional)
  {"type": "list", "items": S, "min_len": 0, "max_len": 20}
  {"type": "tuple", "items": [S1, S2]}
  {"type": "record", "fields": {"name": S}, "optional": ["name"]}
  {"type": "map", "keys": S, "values": S, "max_len": 5}
  {"type": "oneof", "options": [S1, S2]}
  {"type": "nullable", "inner": S}
  {"type": "ops", "ctor": S_list, "methods": {"push": [S], "pop": []}, "max_ops": 8}

Every value generated is plain Python (int, float, bool, None, str, list,
dict). Generation is pure: same Rng state -> same value.
"""

from __future__ import annotations

import itertools
import math
import struct
from typing import Any, Iterator

from .prng import Rng

INT_EDGES = [0, 1, -1, 2, -2, 7, -7, 10, 127, 128, 255, 256, 2**31 - 1, 2**31, -(2**31), 2**32,
             2**53 - 1, 2**53, 2**53 + 1, -(2**53), 2**63 - 1]
FLOAT_EDGES = [0.0, -0.0, 1.0, -1.0, 0.5, -0.5, 1.5, 2.5, -1.5, -2.5, 0.1, 0.2, 0.3, 1 / 3,
               0.1 + 0.2, 1e-7, 1e-300, 5e-324, 2.2250738585072014e-308, 1e16, 1e21, 2.0**53,
               2.0**53 + 2, 1.7976931348623157e308, -1.7976931348623157e308, 123.456, 1e-21, 0.035]
FLOAT_SPECIALS = [math.nan, math.inf, -math.inf]
STR_EDGES = ["", " ", "a", "A", "0", "10", "9", "-1", "1e3", " 12 ", "0x10", "NaN", "null", "true",
             "aA", "Aa", "a b", "é", "é", "ß", "İ", "😀", "a😀b", "\u0000", "\t\n", "مرحبا",
             "ǅ", "ﬁ", "Ⅻ", "١٢", "__proto__", "constructor", "toString"]
DEFAULT_ALPHABET = "ab AZ09-_.é😀"

_DEFAULT_LIST_MAX = 12
STR_MAX_LEN = 16  # one default for generate / conforms / domain_size / enumerate_all


class SchemaError(ValueError):
    pass


def _t(s: dict) -> str:
    try:
        return s["type"]
    except (KeyError, TypeError):
        raise SchemaError(f"schema without type: {s!r}") from None


# ------------------------------------------------------------------ validate

def validate(s: Any, path: str = "$") -> None:
    if not isinstance(s, dict):
        raise SchemaError(f"{path}: schema must be an object")
    t = _t(s)
    known = {"int", "float", "bool", "null", "const", "enum", "str", "list", "tuple", "record",
             "map", "oneof", "nullable", "ops"}
    if t not in known:
        raise SchemaError(f"{path}: unknown type {t!r}")
    if t == "int" and s.get("min", 0) > s.get("max", 0) and "min" in s and "max" in s:
        raise SchemaError(f"{path}: min > max")
    if t == "enum" and not s.get("values"):
        raise SchemaError(f"{path}: enum needs values")
    if t == "list":
        validate(s.get("items"), path + "[*]")
        if s.get("min_len", 0) > s.get("max_len", _DEFAULT_LIST_MAX):
            raise SchemaError(f"{path}: min_len > max_len")
    if t == "tuple":
        for i, x in enumerate(s.get("items", [])):
            validate(x, f"{path}[{i}]")
    if t == "record":
        if not isinstance(s.get("fields"), dict):
            raise SchemaError(f"{path}: record needs fields")
        for k, x in s["fields"].items():
            validate(x, f"{path}.{k}")
    if t == "map":
        validate(s.get("keys"), path + "<key>")
        validate(s.get("values"), path + "<value>")
    if t == "oneof":
        if not s.get("options"):
            raise SchemaError(f"{path}: oneof needs options")
        for i, x in enumerate(s["options"]):
            validate(x, f"{path}|{i}")
    if t == "nullable":
        validate(s.get("inner"), path + "?")
    if t == "ops":
        validate(s.get("ctor", {"type": "tuple", "items": []}), path + ".ctor")
        for m, args in s.get("methods", {}).items():
            for i, a in enumerate(args):
                validate(a, f"{path}.{m}[{i}]")


# ------------------------------------------------------------------ helpers

def _int_bounds(s: dict) -> tuple[int, int]:
    return int(s.get("min", -(2**31))), int(s.get("max", 2**31 - 1))


def _float_ok(s: dict, x: float) -> bool:
    if math.isnan(x):
        return bool(s.get("nan", False))
    if math.isinf(x):
        return bool(s.get("inf", False))
    if x == 0 and math.copysign(1, x) < 0 and not s.get("neg_zero", True):
        return False
    lo, hi = s.get("min"), s.get("max")
    if lo is not None and x < lo:
        return False
    if hi is not None and x > hi:
        return False
    if s.get("integral") and x != int(x):
        return False
    return True


def _len_bounds(s: dict) -> tuple[int, int]:
    return int(s.get("min_len", 0)), int(s.get("max_len", _DEFAULT_LIST_MAX))


def _alphabet(s: dict) -> str:
    return s.get("alphabet") or DEFAULT_ALPHABET


def _str_ok(s: dict, x: str) -> bool:
    lo, hi = _len_bounds({"min_len": s.get("min_len", 0), "max_len": s.get("max_len", STR_MAX_LEN)})
    if not lo <= len(x) <= hi:
        return False
    if s.get("alphabet") and any(c not in s["alphabet"] for c in x):
        return False
    return True


def edges(s: dict) -> list:
    """Hand-picked boundary values that satisfy the schema."""
    t = _t(s)
    if t == "int":
        lo, hi = _int_bounds(s)
        cand = INT_EDGES + [lo, hi, lo + 1, hi - 1] + s.get("edges", [])
        out = []
        for c in cand:
            if lo <= c <= hi and c not in out:
                out.append(c)
        for c in list(out):
            if lo <= -c <= hi and -c not in out:
                out.append(-c)
        return out
    if t == "float":
        cand = FLOAT_EDGES + FLOAT_SPECIALS + [s.get("min"), s.get("max")] + s.get("edges", [])
        out = []
        seen = set()
        for c in cand:
            if c is None:
                continue
            c = float(c)
            key = struct.pack("<d", c) if not math.isnan(c) else b"nan"
            if key in seen or not _float_ok(s, c):
                continue
            seen.add(key)
            out.append(c)
        return out
    if t == "bool":
        return [False, True]
    if t == "null":
        return [None]
    if t == "const":
        return [s["value"]]
    if t == "enum":
        return list(s["values"])
    if t == "str":
        out = [x for x in STR_EDGES + s.get("edges", []) if _str_ok(s, x)]
        lo, _ = _len_bounds({"min_len": s.get("min_len", 0), "max_len": s.get("max_len", STR_MAX_LEN)})
        if lo > 0:
            a = _alphabet(s)
            out.append(a[0] * lo)
        return out
    if t == "nullable":
        return [None] + edges(s["inner"])[:12]
    if t == "oneof":
        out = []
        for o in s["options"]:
            out.extend(edges(o)[:8])
        return out
    return []  # composites: edges come from structured generation below


# ------------------------------------------------------------------ generate

def generate(s: dict, rng: Rng, size: int = 10, edge_p: float = 0.25) -> Any:
    """Random value. `size` scales lengths/magnitudes; `edge_p` biases toward edges."""
    t = _t(s)
    if t in ("int", "float", "str", "enum", "bool", "null", "const") and rng.chance(edge_p):
        e = edges(s)
        if e:
            return rng.choice(e)
    if t == "int":
        lo, hi = _int_bounds(s)
        mag = 10 ** min(1 + size // 3, 18)
        if rng.chance(0.7):
            a, b = max(lo, -mag), min(hi, mag)
            if a <= b:
                return rng.randint(a, b)
        return rng.randint(lo, hi)
    if t == "float":
        for _ in range(20):
            r = rng.random()
            if r < 0.35:
                lo, hi = s.get("min", -(10.0 ** min(size, 12))), s.get("max", 10.0 ** min(size, 12))
                x = rng.uniform(float(lo), float(hi))
            elif r < 0.55:
                # short decimals: where rounding/formatting bugs live
                x = rng.randint(-10**min(size, 9), 10**min(size, 9)) / (10 ** rng.randint(0, 4))
            elif r < 0.7:
                x = float(rng.randint(-(10**min(size, 6)), 10**min(size, 6))) + rng.choice([0.0, 0.5, 0.25])
            elif r < 0.85:
                x = rng.float_bits()
            else:
                lo, hi = s.get("min", -1.0), s.get("max", 1.0)
                x = rng.uniform(float(lo), float(hi))
            if _float_ok(s, x):
                return x
        e = edges(s)
        return rng.choice(e) if e else 0.0
    if t == "bool":
        return rng.chance(0.5)
    if t == "null":
        return None
    if t == "const":
        return s["value"]
    if t == "enum":
        return rng.choice(s["values"])
    if t == "str":
        lo, hi = _len_bounds({"min_len": s.get("min_len", 0), "max_len": s.get("max_len", STR_MAX_LEN)})
        n = rng.randint(lo, max(lo, min(hi, lo + size)))
        a = _alphabet(s)
        return "".join(rng.choice(a) for _ in range(n))
    if t == "list":
        lo, hi = _len_bounds(s)
        n = rng.randint(lo, max(lo, min(hi, lo + size)))
        items = s["items"]
        shape = rng.random()
        if n >= 2 and shape < 0.12:  # all ties
            v = generate(items, rng, size, edge_p)
            return [v for _ in range(n)]
        out = [generate(items, rng, size, edge_p) for _ in range(n)]
        if n >= 2 and shape < 0.25:
            try:
                out.sort(reverse=rng.chance(0.5), key=_sortable)
            except TypeError:
                pass
        if n >= 2 and 0.25 <= shape < 0.33:  # duplicates sprinkled in
            out[rng.below(n)] = out[rng.below(n)]
        return out
    if t == "tuple":
        return [generate(x, rng, size, edge_p) for x in s["items"]]
    if t == "record":
        opt = set(s.get("optional", []))
        out = {}
        for k, x in s["fields"].items():
            if k in opt and rng.chance(0.25):
                continue
            out[k] = generate(x, rng, size, edge_p)
        return out
    if t == "map":
        lo, hi = _len_bounds({"min_len": s.get("min_len", 0), "max_len": s.get("max_len", 5)})
        n = rng.randint(lo, max(lo, min(hi, lo + size)))
        out = {}
        for _ in range(n * 2):
            if len(out) >= n:
                break
            k = generate(s["keys"], rng, size, edge_p)
            try:
                out[k] = generate(s["values"], rng, size, edge_p)
            except TypeError:
                continue
        return out
    if t == "oneof":
        return generate(rng.choice(s["options"]), rng, size, edge_p)
    if t == "nullable":
        return None if rng.chance(0.15) else generate(s["inner"], rng, size, edge_p)
    if t == "ops":
        ctor = generate(s.get("ctor", {"type": "tuple", "items": []}), rng, size, edge_p)
        methods = s.get("methods", {})
        names = list(methods)
        n = rng.randint(0, s.get("max_ops", 8)) if names else 0
        ops = [[m, [generate(a, rng, size, edge_p) for a in methods[m]]] for m in (rng.choice(names) for _ in range(n))]
        return {"ctor": ctor, "ops": ops}
    raise SchemaError(f"cannot generate {t}")


def _sortable(x: Any):
    if isinstance(x, float) and math.isnan(x):
        return (1, 0.0)
    if isinstance(x, (int, float)) and not isinstance(x, bool):
        return (0, x)
    return (2, str(x))


# ------------------------------------------------------------------ enumerate

def domain_size(s: dict, cap: int = 10**7) -> int | None:
    """Exact number of values, or None if infinite / larger than cap."""
    t = _t(s)
    if t == "int":
        if "min" not in s or "max" not in s:
            return None
        n = s["max"] - s["min"] + 1
        return n if n <= cap else None
    if t == "bool":
        return 2
    if t in ("null", "const"):
        return 1
    if t == "enum":
        return len(s["values"])
    if t == "float":
        return len(s["values"]) if "values" in s else None
    if t == "str":
        if "alphabet" not in s:
            return None
        a = len(s["alphabet"])
        lo, hi = _len_bounds({"min_len": s.get("min_len", 0), "max_len": s.get("max_len", STR_MAX_LEN)})
        n = sum(a**k for k in range(lo, hi + 1))
        return n if n <= cap else None
    if t == "nullable":
        n = domain_size(s["inner"], cap)
        return None if n is None else n + 1
    if t == "oneof":
        total = 0
        for o in s["options"]:
            n = domain_size(o, cap)
            if n is None:
                return None
            total += n
        return total if total <= cap else None
    if t in ("tuple", "record"):
        parts = s["items"] if t == "tuple" else list(s["fields"].values())
        total = 1
        for p in parts:
            n = domain_size(p, cap)
            if n is None:
                return None
            total *= n
            if total > cap:
                return None
        if t == "record" and s.get("optional"):
            return None  # keep proofs simple: optional fields not enumerated
        return total
    if t == "list":
        n = domain_size(s["items"], cap)
        if n is None:
            return None
        lo, hi = _len_bounds(s)
        total = sum(n**k for k in range(lo, hi + 1))
        return total if total <= cap else None
    return None


def enumerate_all(s: dict) -> Iterator[Any]:
    """Every value of a finite schema, in a fixed order."""
    t = _t(s)
    if t == "int":
        yield from range(s["min"], s["max"] + 1)
    elif t == "bool":
        yield from (False, True)
    elif t == "null":
        yield None
    elif t == "const":
        yield s["value"]
    elif t == "enum":
        yield from s["values"]
    elif t == "float":
        yield from (float(x) for x in s["values"])
    elif t == "str":
        lo, hi = _len_bounds({"min_len": s.get("min_len", 0), "max_len": s.get("max_len", STR_MAX_LEN)})
        for k in range(lo, hi + 1):
            for combo in itertools.product(s["alphabet"], repeat=k):
                yield "".join(combo)
    elif t == "nullable":
        yield None
        yield from enumerate_all(s["inner"])
    elif t == "oneof":
        for o in s["options"]:
            yield from enumerate_all(o)
    elif t == "tuple":
        for combo in itertools.product(*(list(enumerate_all(x)) for x in s["items"])):
            yield list(combo)
    elif t == "record":
        keys = list(s["fields"])
        for combo in itertools.product(*(list(enumerate_all(s["fields"][k])) for k in keys)):
            yield dict(zip(keys, combo))
    elif t == "list":
        lo, hi = _len_bounds(s)
        items = list(enumerate_all(s["items"]))
        for k in range(lo, hi + 1):
            for combo in itertools.product(items, repeat=k):
                yield list(combo)
    else:
        raise SchemaError(f"cannot enumerate {t}")


# ------------------------------------------------------------------ conform

def conforms(s: dict, v: Any) -> bool:
    """Does v satisfy the schema? Used to label attacks out_of_domain."""
    t = _t(s)
    if t == "int":
        lo, hi = _int_bounds(s)
        return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi
    if t == "float":
        return isinstance(v, (int, float)) and not isinstance(v, bool) and _float_ok(s, float(v))
    if t == "bool":
        return isinstance(v, bool)
    if t == "null":
        return v is None
    if t == "const":
        return v == s["value"]
    if t == "enum":
        return v in s["values"]
    if t == "str":
        return isinstance(v, str) and _str_ok(s, v)
    if t == "list":
        lo, hi = _len_bounds(s)
        return isinstance(v, list) and lo <= len(v) <= hi and all(conforms(s["items"], x) for x in v)
    if t == "tuple":
        return isinstance(v, (list, tuple)) and len(v) == len(s["items"]) and all(conforms(a, x) for a, x in zip(s["items"], v))
    if t == "record":
        if not isinstance(v, dict):
            return False
        opt = set(s.get("optional", []))
        for k, x in s["fields"].items():
            if k not in v:
                if k not in opt:
                    return False
            elif not conforms(x, v[k]):
                return False
        return all(k in s["fields"] for k in v)
    if t == "map":
        return isinstance(v, dict) and all(conforms(s["keys"], k) and conforms(s["values"], x) for k, x in v.items())
    if t == "oneof":
        return any(conforms(o, v) for o in s["options"])
    if t == "nullable":
        return v is None or conforms(s["inner"], v)
    if t == "ops":
        return isinstance(v, dict) and "ops" in v
    return False


# ------------------------------------------------------------------ mutate

def mutate(s: dict, v: Any, rng: Rng, size: int = 10) -> Any:
    """One small schema-respecting change to v (novelty-guided search)."""
    t = _t(s)
    if t == "int":
        lo, hi = _int_bounds(s)
        c = rng.choice([v + 1, v - 1, -v, v * 2, v // 2, rng.choice(edges(s) or [v])])
        return min(hi, max(lo, c)) if isinstance(c, int) else v
    if t == "float":
        if isinstance(v, float) and math.isfinite(v):
            cands = [v + 1, v - 1, -v, v * 2, v / 2, math.nextafter(v, math.inf), math.nextafter(v, -math.inf),
                     round(v), round(v, 1) + 0.05, float(int(v)) + 0.5]
        else:
            cands = []
        cands += edges(s)
        for _ in range(8):
            c = float(rng.choice(cands)) if cands else 0.0
            if _float_ok(s, c):
                return c
        return v
    if t in ("bool", "enum", "null", "const", "str", "nullable", "oneof") and not (t == "str" and v and rng.chance(0.5)):
        return generate(s, rng, size, edge_p=0.5)
    if t == "str":
        i = rng.below(len(v))
        op = rng.below(3)
        a = _alphabet(s)
        if op == 0:
            out = v[:i] + v[i + 1:]
        elif op == 1:
            out = v[:i] + rng.choice(a) + v[i:]
        else:
            out = v[:i] + rng.choice(a) + v[i + 1:]
        return out if _str_ok(s, out) else v
    if t == "list":
        lo, hi = _len_bounds(s)
        v = list(v)
        op = rng.below(6)
        if op == 0 and len(v) > lo:
            del v[rng.below(len(v))]
        elif op == 1 and len(v) < hi:
            v.insert(rng.below(len(v) + 1), generate(s["items"], rng, size))
        elif op == 2 and len(v) < hi and v:
            v.insert(rng.below(len(v) + 1), rng.choice(v))  # duplicate
        elif op == 3 and len(v) >= 2:
            i, j = rng.below(len(v)), rng.below(len(v))
            v[i], v[j] = v[j], v[i]
        elif v:
            i = rng.below(len(v))
            v[i] = mutate(s["items"], v[i], rng, size)
        return v
    if t == "tuple":
        v = list(v)
        if v:
            i = rng.below(len(v))
            v[i] = mutate(s["items"][i], v[i], rng, size)
        return v
    if t == "record":
        v = dict(v)
        keys = list(s["fields"])
        k = rng.choice(keys)
        if k in v:
            v[k] = mutate(s["fields"][k], v[k], rng, size)
        else:
            v[k] = generate(s["fields"][k], rng, size)
        return v
    if t == "ops":
        v = {"ctor": v["ctor"], "ops": [list(o) for o in v["ops"]]}
        methods = s.get("methods", {})
        if v["ops"] and rng.chance(0.4):
            del v["ops"][rng.below(len(v["ops"]))]
        elif methods and len(v["ops"]) < s.get("max_ops", 8):
            m = rng.choice(list(methods))
            v["ops"].insert(rng.below(len(v["ops"]) + 1), [m, [generate(a, rng, size) for a in methods[m]]])
        return v
    return generate(s, rng, size)


# ------------------------------------------------------------------ shrink

def shrink_candidates(s: dict, v: Any) -> Iterator[Any]:
    """Simpler in-schema variants of v, most aggressive first."""
    t = _t(s)
    if t == "int":
        lo, hi = _int_bounds(s)
        target = 0 if lo <= 0 <= hi else (lo if lo > 0 else hi)
        seen = set()
        for c in (target, v - (v - target) // 2, v - 1 if v > target else v + 1):
            if c != v and lo <= c <= hi and c not in seen:
                seen.add(c)
                yield c
    elif t == "float":
        if not isinstance(v, float) or not math.isfinite(v):
            for c in (0.0, 1.0):
                if _float_ok(s, c):
                    yield c
            return
        cands = [0.0, 1.0, float(math.trunc(v)), float(round(v))]
        for d in range(0, 6):
            cands.append(round(v, d))
        cands.append(v / 2)
        seen = {struct.pack("<d", v)}
        for c in cands:
            k = struct.pack("<d", c)
            if k in seen or not _float_ok(s, c):
                continue
            if abs(c) > abs(v) and len(repr(c)) >= len(repr(v)):
                continue
            seen.add(k)
            yield c
    elif t == "str":
        lo = s.get("min_len", 0)
        n = len(v)
        chunk = n // 2
        while chunk >= 1:
            for i in range(0, n, chunk):
                c = v[:i] + v[i + chunk:]
                if len(c) >= lo and _str_ok(s, c):
                    yield c
            chunk //= 2
        a = _alphabet(s)
        for i, ch in enumerate(v):
            if ch != a[0]:
                c = v[:i] + a[0] + v[i + 1:]
                if _str_ok(s, c):
                    yield c
    elif t == "list":
        lo, _ = _len_bounds(s)
        n = len(v)
        chunk = n // 2
        while chunk >= 1:  # ddmin-style chunk removal
            for i in range(0, n, chunk):
                c = v[:i] + v[i + chunk:]
                if len(c) >= lo:
                    yield c
            chunk //= 2
        for i, x in enumerate(v):
            for c in shrink_candidates(s["items"], x):
                yield v[:i] + [c] + v[i + 1:]
    elif t == "tuple":
        for i, x in enumerate(v):
            for c in shrink_candidates(s["items"][i], x):
                yield v[:i] + [c] + v[i + 1:]
    elif t == "record":
        opt = set(s.get("optional", []))
        for k in list(v):
            if k in opt:
                yield {kk: x for kk, x in v.items() if kk != k}
        for k, x in v.items():
            if k in s["fields"]:
                for c in shrink_candidates(s["fields"][k], x):
                    yield {**v, k: c}
    elif t == "map":
        for k in list(v):
            yield {kk: x for kk, x in v.items() if kk != k}
        for k, x in v.items():
            for c in shrink_candidates(s["values"], x):
                yield {**v, k: c}
    elif t == "nullable":
        if v is not None:
            for c in shrink_candidates(s["inner"], v):
                yield c
    elif t == "oneof":
        for o in s["options"]:
            if conforms(o, v):
                yield from shrink_candidates(o, v)
                break
    elif t == "enum":
        i = s["values"].index(v) if v in s["values"] else 0
        for c in s["values"][:i]:
            yield c
    elif t == "bool":
        if v:
            yield False
    elif t == "ops":
        ops = v["ops"]
        n = len(ops)
        chunk = n // 2
        while chunk >= 1:
            for i in range(0, n, chunk):
                yield {"ctor": v["ctor"], "ops": ops[:i] + ops[i + chunk:]}
            chunk //= 2
        methods = s.get("methods", {})
        for i, (m, args) in enumerate(ops):
            for j, a in enumerate(args):
                for c in shrink_candidates(methods[m][j], a):
                    new = [list(o) for o in ops]
                    new[i] = [m, args[:j] + [c] + args[j + 1:]]
                    yield {"ctor": v["ctor"], "ops": new}
        ctor_s = s.get("ctor", {"type": "tuple", "items": []})
        for c in shrink_candidates(ctor_s, v["ctor"]):
            yield {"ctor": c, "ops": ops}


def size_of(v: Any) -> int:
    """Rough complexity measure; shrinking must strictly reduce (size, text)."""
    if isinstance(v, (list, tuple)):
        return 1 + sum(size_of(x) for x in v)
    if isinstance(v, dict):
        return 1 + sum(size_of(x) for x in v.values())
    if isinstance(v, str):
        return 1 + len(v)
    if isinstance(v, bool) or v is None:
        return 1
    if isinstance(v, int):
        return 1 + len(str(abs(v)))
    if isinstance(v, float):
        return 2 + (len(repr(v)) if math.isfinite(v) else 4)
    return 1


# ------------------------------------------------------------------ features

FEATURES = ["has_nan", "has_inf", "has_neg_zero", "has_negative", "has_zero", "has_empty_list",
            "has_singleton_list", "has_duplicates", "has_sorted_list", "has_x5_float", "has_non_integer_float",
            "has_huge_int", "has_empty_str", "has_non_ascii", "has_astral", "has_whitespace_str"]


def features(v: Any) -> set[str]:
    """Fixed predicate library over an input, for divergence-region mining."""
    out: set[str] = set()
    _feat(v, out)
    return out


def _feat(v: Any, out: set[str]) -> None:
    if isinstance(v, bool) or v is None:
        return
    if isinstance(v, float):
        if math.isnan(v):
            out.add("has_nan")
            return
        if math.isinf(v):
            out.add("has_inf")
            return
        if v == 0:
            out.add("has_zero")
            if math.copysign(1, v) < 0:
                out.add("has_neg_zero")
        if v < 0:
            out.add("has_negative")
        if v != int(v):
            out.add("has_non_integer_float")
            if (v * 2) == int(v * 2):
                out.add("has_x5_float")
        return
    if isinstance(v, int):
        if v < 0:
            out.add("has_negative")
        if v == 0:
            out.add("has_zero")
        if abs(v) > 2**31:
            out.add("has_huge_int")
        return
    if isinstance(v, str):
        if v == "":
            out.add("has_empty_str")
        if any(ord(c) > 127 for c in v):
            out.add("has_non_ascii")
        if any(ord(c) > 0xFFFF for c in v):
            out.add("has_astral")
        if v != v.strip():
            out.add("has_whitespace_str")
        return
    if isinstance(v, (list, tuple)):
        if len(v) == 0:
            out.add("has_empty_list")
        elif len(v) == 1:
            out.add("has_singleton_list")
        else:
            scal = [x for x in v if isinstance(x, (int, float, str)) and not isinstance(x, bool)]
            if len(scal) == len(v):
                try:
                    keys = [repr(x) for x in v]
                    if len(set(keys)) < len(keys):
                        out.add("has_duplicates")
                    if all(not (isinstance(x, float) and math.isnan(x)) for x in v) and list(v) == sorted(v):
                        out.add("has_sorted_list")
                except TypeError:
                    pass
        for x in v:
            _feat(x, out)
        return
    if isinstance(v, dict):
        for x in v.values():
            _feat(x, out)
