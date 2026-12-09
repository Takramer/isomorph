"""Pair spec: what to call on each side, how to feed it, how to compare.

{
  "pair": "rsi",
  "a": {"root": "/w/A", "module": "pkg/indicators.py", "export": "rsi",
        "args": ["closes", "period"]},
  "b": {"root": "/w/B", "module": "src/ta.js", "export": "relStrength",
        "args": [{"field": "period"}, "closes"], "result": "value"},
  "input": {"type": "record", "fields": {"closes": {...}, "period": {...}}},
  "predicate": {"float": {"abs": 1e-9, "rel": 1e-9}},
  "domains": {"tiny": {...schema small enough to enumerate...}},
  "generator": "gen.py",          optional: def gen(rng, size, index) -> input
  "timeout_ms": 5000,
  "observe_args": false            detect input mutation (one side mutates, other doesn't)
}

Side "args" (how the input becomes a call):
  ["closes", "period"]          positional, by record field name
  [{"field": "x"}, {"const": 3}]   explicit forms; "const" passes a literal
  "record"                      pass the whole input as one argument (an options object)
  "spread"                      input is a list; spread it as the arguments
  {"kwargs": ["a", "b"]}        python keyword arguments
  omitted                       record -> fields positionally in declared order; else one arg
Side "result": dotted path into the return value ("value", "0", "stats.mean").
Side "methods": {"push": "add"} rename ops for stateful (input type "ops") pairs.
Side "lang": "python" | "node"  (inferred from the module extension).
For anything the declarative adapter can't express, point "module" at a small
adapter file you write that imports the real target and reshapes the call.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from typing import Any

from . import codec, schema
from .workers import lang_of


class SpecError(ValueError):
    pass


def load(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        try:
            spec = json.load(f)
        except json.JSONDecodeError as e:
            raise SpecError(f"{path}: invalid JSON: {e}") from None
    spec["_path"] = os.path.abspath(path)
    spec["_dir"] = os.path.dirname(os.path.abspath(path))
    validate(spec)
    return spec


def validate(spec: dict) -> list[str]:
    """Static checks only. Never imports or executes target code."""
    errs = []
    warns = []
    if not spec.get("pair") or not isinstance(spec["pair"], str):
        errs.append("pair: required string name")
    elif not all(c.isalnum() or c in "-_." for c in spec["pair"]):
        errs.append("pair: use letters, digits, - _ . only (it becomes a file name)")
    for side in ("a", "b"):
        s = spec.get(side)
        if not isinstance(s, dict):
            errs.append(f"{side}: required object")
            continue
        if not s.get("module"):
            errs.append(f"{side}.module: required")
            continue
        root = _resolve_root(spec, s)
        lang = lang_of(s["module"], s.get("lang"))
        if lang not in ("python", "node"):
            errs.append(f"{side}.lang: unsupported {lang!r}")
        mod_path = os.path.join(root, s["module"])
        looks_like_file = s["module"].endswith((".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts")) or "/" in s["module"]
        if looks_like_file and not os.path.exists(mod_path):
            errs.append(f"{side}.module: {mod_path} does not exist")
        if s["module"].endswith(".tsx"):
            errs.append(f"{side}.module: .tsx must be built to JS first")
        elif s["module"].endswith((".ts", ".mts", ".cts")):
            from .workers import node_strips_types

            if not node_strips_types():
                errs.append(f"{side}.module: running TypeScript directly needs Node >= 22.6; build it to JS first")
        args = s.get("args")
        if isinstance(args, dict) and "kwargs" in args and lang != "python":
            errs.append(f"{side}.args: kwargs only exist in python")
    try:
        schema.validate(spec.get("input"))
    except schema.SchemaError as e:
        errs.append(f"input: {e}")
    for name, d in (spec.get("domains") or {}).items():
        try:
            schema.validate(d)
            if schema.domain_size(d) is None:
                warns.append(f"domains.{name}: not finite or larger than 10^7 values; cannot be enumerated")
        except schema.SchemaError as e:
            errs.append(f"domains.{name}: {e}")
    pred = spec.get("predicate") or {}
    f = pred.get("float", "exact")
    if f != "exact" and not (isinstance(f, dict) and set(f) <= {"abs", "rel", "ulp"}):
        errs.append("predicate.float: 'exact' or {abs, rel, ulp}")
    if pred.get("errors", "any") not in ("any", "typed"):
        errs.append("predicate.errors: 'any' or 'typed'")
    if spec.get("generator") and not os.path.exists(os.path.join(spec.get("_dir", "."), spec["generator"])):
        errs.append(f"generator: {spec['generator']} not found")
    if errs:
        raise SpecError("; ".join(errs))
    return warns


def _resolve_root(spec: dict, side: dict) -> str:
    root = side.get("root", ".")
    if not os.path.isabs(root):
        root = os.path.join(spec.get("_dir", "."), root)
    return os.path.abspath(root)


def side_config(spec: dict, which: str) -> dict:
    s = dict(spec[which])
    s["root"] = _resolve_root(spec, s)
    s["lang"] = lang_of(s["module"], s.get("lang"))
    return s


def is_stateful(spec: dict) -> bool:
    return spec["input"]["type"] == "ops"


def build_payload(spec: dict, side: dict, value: Any) -> dict:
    """Turn one input into the wire request for one side."""
    if is_stateful(spec):
        ren = side.get("methods") or {}
        return {"ctor": codec.encode(list(value.get("ctor") or [])),
                "ops": [[ren.get(m, m), codec.encode(list(a))] for m, a in value["ops"]]}
    form = side.get("args")
    kwargs = None
    if form is None:
        args = list(value.values()) if spec["input"]["type"] == "record" and isinstance(value, dict) else [value]
        if spec["input"]["type"] == "record":
            args = [value.get(k, codec.UNDEFINED) for k in spec["input"]["fields"]]
    elif form == "record":
        args = [value]
    elif form == "spread":
        args = list(value)
    elif isinstance(form, dict) and "kwargs" in form:
        args = []
        kwargs = {k: value[k] for k in form["kwargs"] if k in value}
    elif isinstance(form, list):
        args = []
        for a in form:
            if isinstance(a, str):
                args.append(value.get(a, codec.UNDEFINED) if isinstance(value, dict) else value)
            elif isinstance(a, dict) and "const" in a:
                args.append(a["const"])
            elif isinstance(a, dict) and "field" in a:
                args.append(value.get(a["field"], codec.UNDEFINED))
            else:
                raise SpecError(f"bad args entry {a!r}")
        # trailing undefined (omitted optional field) means "argument not passed"
        while args and args[-1] is codec.UNDEFINED:
            args.pop()
    else:
        raise SpecError(f"bad args form {form!r}")
    msg = {"args": codec.encode(args)}
    if kwargs is not None:
        msg["kwargs"] = codec.encode(kwargs)
    return msg


def extract_result(side: dict, value: Any) -> Any:
    path = side.get("result")
    if not path:
        return value
    cur = value
    for part in str(path).split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, (list, tuple)) and part.lstrip("-").isdigit() and -len(cur) <= int(part) < len(cur):
            cur = cur[int(part)]
        elif isinstance(cur, codec.Tagged) and cur.tag == "$object":
            fields = codec.decode(cur.payload.get("fields", {}))
            if part not in fields:
                return codec.UNDEFINED
            cur = fields[part]
        else:
            return codec.UNDEFINED
    return cur


def load_generator(spec: dict):
    """(gen, mutate, shrink) from the spec's generator file. mutate and shrink
    are optional: `def mutate(rng, value)` returns a perturbed copy;
    `def shrink(value)` yields smaller candidates. (None, None, None) if none."""
    g = spec.get("generator")
    if not g:
        return None, None, None
    path = os.path.join(spec["_dir"], g)
    mspec = importlib.util.spec_from_file_location("_isomorph_user_generator", path)
    mod = importlib.util.module_from_spec(mspec)
    mspec.loader.exec_module(mod)
    if not hasattr(mod, "gen"):
        raise SpecError(f"generator {g} must define gen(rng, size, index)")
    return mod.gen, getattr(mod, "mutate", None), getattr(mod, "shrink", None)


def file_sha(path: str) -> str | None:
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def manifest(spec: dict) -> dict:
    """Hashes of everything that determines results: spec, targets, generator, engine."""
    from . import __version__

    engine_dir = os.path.dirname(os.path.abspath(__file__))
    eng = hashlib.sha256()
    # only modules that change what gets executed or how it is compared
    for rel in ("codec.py", "predicates.py", "schema.py", "prng.py", "engine.py", "spec.py", "workers.py",
                "workers/py_worker.py", "workers/node_worker.mjs"):
        with open(os.path.join(engine_dir, rel), "rb") as f:
            eng.update(rel.encode() + f.read())
    out = {"engine_version": __version__, "engine_sha": eng.hexdigest()[:16],
           "spec_sha": file_sha(spec["_path"]) if spec.get("_path") else None}
    for which in ("a", "b"):
        s = side_config(spec, which)
        out[f"{which}_target_sha"] = file_sha(os.path.join(s["root"], s["module"]))
    if spec.get("generator"):
        out["generator_sha"] = file_sha(os.path.join(spec["_dir"], spec["generator"]))
    return out
