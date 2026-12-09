"""Cross-language value codec.

Values cross the Python <-> Node boundary as JSON with tagged objects for
everything JSON cannot carry faithfully. Both workers implement the same
encoding (see workers/node_worker.mjs), so a NaN in Python arrives as NaN
in Node, a -0.0 stays negative, and a BigInt doesn't silently become a lossy
double.

Tags (a dict with exactly one "$"-prefixed key):

  {"$float": "nan" | "inf" | "-inf" | "-0" | "<digits>"}  (digits: a JS Number past 2^53,
                                which is a double, not an exact integer)
  {"$int": "<decimal>"}         Python int outside +-2**53 (JS: Number, lossy)
  {"$bigint": "<decimal>"}      JS BigInt (Python: int)
  {"$undefined": 1}             JS undefined
  {"$bytes": "<base64>"}        bytes / Uint8Array / Buffer
  {"$tuple": [...]}             Python tuple (JS: array)
  {"$set": [...]}               set / Set (items sorted by canonical key)
  {"$map": [[k, v], ...]}       dict with non-str keys / JS Map
  {"$date": "<iso8601>"}        datetime / Date, as UTC "....sssZ" (naive datetimes are UTC)
  {"$error": {"type", "message"}}  raised exception / thrown error
  {"$object": {"class", "fields"}} class instance (public fields)
  {"$repr": "<text>"}           anything else (functions, cycles, depth cap)
  {"$esc": {...}}               a plain dict whose keys start with "$"

Plain dicts keep insertion order on the wire; comparison is key-order
insensitive by default (see predicates.py) because Python dicts and JS
objects order integer-like keys differently.
"""

from __future__ import annotations

import base64
import datetime as _dt
import decimal
import enum
import fractions
import json
import math
from typing import Any

SAFE_INT = 2**53 - 1
MAX_DEPTH = 64


class _Undefined:
    """Python stand-in for JS `undefined`."""

    _inst = None

    def __new__(cls):
        if cls._inst is None:
            cls._inst = super().__new__(cls)
        return cls._inst

    def __repr__(self) -> str:
        return "undefined"

    def __bool__(self) -> bool:
        return False


UNDEFINED = _Undefined()


class Tagged:
    """A decoded value Python can't represent natively (error, repr, object)."""

    __slots__ = ("tag", "payload")

    def __init__(self, tag: str, payload: Any):
        self.tag = tag
        self.payload = payload

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Tagged) and self.tag == other.tag and self.payload == other.payload

    def __hash__(self) -> int:
        return hash((self.tag, json.dumps(self.payload, sort_keys=True, default=str)))

    def __repr__(self) -> str:
        return f"Tagged({self.tag!r}, {self.payload!r})"


def error(type_: str, message: str = "") -> Tagged:
    return Tagged("$error", {"type": type_, "message": message})


def is_error(v: Any) -> bool:
    return isinstance(v, Tagged) and v.tag == "$error"


# --------------------------------------------------------------------------
# encode: Python value -> JSON-safe structure


def encode(v: Any, _depth: int = 0, _seen: set | None = None) -> Any:
    if _depth > MAX_DEPTH:
        return {"$repr": "<max depth>"}
    if v is None or isinstance(v, (bool, str)):
        return v
    if v is UNDEFINED:
        return {"$undefined": 1}
    if isinstance(v, int):
        if -SAFE_INT <= v <= SAFE_INT:
            return v
        return {"$int": str(v)}
    if isinstance(v, float):
        if math.isnan(v):
            return {"$float": "nan"}
        if math.isinf(v):
            return {"$float": "inf" if v > 0 else "-inf"}
        if v == 0.0 and math.copysign(1.0, v) < 0:
            return {"$float": "-0"}
        return v
    if isinstance(v, Tagged):
        return {v.tag: v.payload}
    if isinstance(v, (bytes, bytearray, memoryview)):
        return {"$bytes": base64.b64encode(bytes(v)).decode("ascii")}
    if isinstance(v, _dt.datetime):
        return {"$date": _iso_utc(v)}
    if isinstance(v, _dt.date):
        return {"$date": v.isoformat()}
    if isinstance(v, enum.Enum):
        return encode(v.value, _depth + 1, _seen)  # ports model enums as their plain values
    if isinstance(v, fractions.Fraction):
        return {"$object": {"class": "Fraction", "fields": {"numerator": encode(v.numerator), "denominator": encode(v.denominator)}}}
    if isinstance(v, decimal.Decimal):
        return {"$repr": str(v)}

    _seen = _seen if _seen is not None else set()
    if id(v) in _seen:
        return {"$repr": "<cycle>"}
    _seen.add(id(v))
    try:
        d = _depth + 1
        if isinstance(v, tuple) and not hasattr(v, "_fields"):
            return {"$tuple": [encode(x, d, _seen) for x in v]}
        if isinstance(v, list):
            return [encode(x, d, _seen) for x in v]
        if isinstance(v, (set, frozenset)):
            items = [encode(x, d, _seen) for x in v]
            items.sort(key=canonical_key)
            return {"$set": items}
        if isinstance(v, dict):
            if all(isinstance(k, str) for k in v):
                out = {k: encode(x, d, _seen) for k, x in v.items()}
                if any(k.startswith("$") for k in out):
                    return {"$esc": out}
                return out
            return {"$map": [[encode(k, d, _seen), encode(x, d, _seen)] for k, x in v.items()]}
        if hasattr(v, "_asdict"):  # namedtuple
            return {"$object": {"class": type(v).__name__, "fields": encode(dict(v._asdict()), d, _seen)}}
        if hasattr(v, "tolist"):  # numpy scalars / arrays, without importing numpy
            try:
                return encode(v.tolist(), d, _seen)
            except Exception:
                pass
        if (hasattr(v, "__dict__") or hasattr(v, "__slots__")) and not callable(v):
            raw = dict(vars(v)) if hasattr(v, "__dict__") else {}
            for k in getattr(type(v), "__slots__", ()) or ():
                if hasattr(v, k):
                    raw[k] = getattr(v, k)
            fields = {k: x for k, x in raw.items() if not k.startswith("_")}
            if not fields:  # only private state: comparing {} == {} would hide every difference
                fields = {k: x for k, x in raw.items() if not k.startswith("__")}
            if not fields:
                return {"$repr": _short_repr(v)}
            return {"$object": {"class": type(v).__name__, "fields": encode(fields, d, _seen)}}
        return {"$repr": _short_repr(v)}
    finally:
        _seen.discard(id(v))


def _iso_utc(v: _dt.datetime) -> str:
    """One canonical form for an instant, matching JS Date#toISOString (naive = UTC; workers run TZ=UTC)."""
    if v.tzinfo is not None:
        v = v.astimezone(_dt.timezone.utc).replace(tzinfo=None)
    spec = "milliseconds" if v.microsecond % 1000 == 0 else "microseconds"
    return v.isoformat(timespec=spec) + "Z"


def _short_repr(v: Any) -> str:
    try:
        r = repr(v)
    except Exception:
        r = f"<{type(v).__name__}>"
    return r if len(r) <= 200 else r[:197] + "..."


# --------------------------------------------------------------------------
# decode: JSON structure -> Python value

_FLOATS = {"nan": math.nan, "inf": math.inf, "-inf": -math.inf, "-0": -0.0}


def decode(v: Any) -> Any:
    if isinstance(v, list):
        return [decode(x) for x in v]
    if not isinstance(v, dict):
        return v
    if len(v) == 1:
        (k, p), = v.items()
        if k.startswith("$"):
            if k == "$float":
                return _FLOATS[p] if p in _FLOATS else float(p)  # JS integral Numbers past 2^53
            if k in ("$int", "$bigint"):
                return int(p)
            if k == "$undefined":
                return UNDEFINED
            if k == "$bytes":
                return base64.b64decode(p)
            if k == "$tuple":
                return tuple(decode(x) for x in p)
            if k == "$set":
                # sets of unhashables can't exist in Python; keep as Tagged
                items = [decode(x) for x in p]
                try:
                    return frozenset(items)
                except TypeError:
                    return Tagged("$set", p)
            if k == "$map":
                pairs = [(decode(a), decode(b)) for a, b in p]
                try:
                    return dict(pairs)
                except TypeError:
                    return Tagged("$map", p)
            if k == "$esc":
                return {kk: decode(x) for kk, x in p.items()}
            return Tagged(k, p)
    return {k: decode(x) for k, x in v.items()}


# --------------------------------------------------------------------------
# canonical form: stable text key for hashing / sorting / dedupe


def canonical_key(encoded: Any) -> str:
    """Stable string for an *encoded* value (dict keys sorted)."""
    return json.dumps(encoded, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def dumps(v: Any) -> str:
    """Encode a Python value and serialize to one JSON line."""
    return json.dumps(encode(v), separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def loads(s: str) -> Any:
    return decode(json.loads(s))


def pretty(v: Any, limit: int = 300) -> str:
    """Human-readable rendering of a decoded value for reports."""
    s = _pretty(v)
    return s if len(s) <= limit else s[: limit - 3] + "..."


def _pretty(v: Any) -> str:
    if v is UNDEFINED:
        return "undefined"
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        if math.isnan(v):
            return "NaN"
        if math.isinf(v):
            return "Infinity" if v > 0 else "-Infinity"
        if v == 0 and math.copysign(1, v) < 0:
            return "-0.0"
        return repr(v)
    if isinstance(v, Tagged):
        if v.tag == "$error":
            return f"<throws {v.payload.get('type')}: {v.payload.get('message', '')[:80]}>"
        if v.tag == "$repr":
            return f"<{v.payload}>"
        return json.dumps({v.tag: v.payload}, default=str)
    if isinstance(v, (list, tuple)):
        inner = ", ".join(_pretty(x) for x in v)
        return f"[{inner}]" if isinstance(v, list) else f"({inner})"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{_pretty(k)}: {_pretty(x)}" for k, x in v.items()) + "}"
    if isinstance(v, str):
        try:
            v.encode("utf-8")
        except UnicodeEncodeError:  # lone surrogate (a split UTF-16 pair): show it escaped
            return json.dumps(v, ensure_ascii=True)
        return json.dumps(v, ensure_ascii=False)
    return repr(v)
