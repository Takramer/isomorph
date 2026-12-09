"""The differential engine: execute, search, shrink, recheck, map.

Everything here is deterministic given (spec, seed, engine version): case N
of a stream is generated from sha256(seed|pair|stream|N), budgets count
cases (never wall-clock), and outcomes are written by the engine, never by
the model.

Run directory layout (one per pair, under <out>/runs/<pair>/):
  manifest.json     hashes of spec, targets, generator, engine; seed
  probe.json        self-consistency check (A vs A, B vs B, fresh vs warm)
  cases.jsonl       one line per executed case (full record if non-equal or novel)
  findings.json     divergence clusters by signature, shrunk + rechecked + mapped
  summary.json      counts per origin, ULP histogram, feature table, throughput
  attack-log.jsonl  every reasoned attack: hypothesis, prediction, engine outcome
  enum-<name>.json  exhaustive enumeration results (the only "proven" claims)
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import struct
import time
from typing import Any, Callable, Iterator

from . import codec, schema
from . import spec as specmod
from .predicates import Predicate, Stats, Verdict, kind
from .prng import Rng, derive
from .workers import Worker, WorkerError, make_scratch

BUDGETS = {"small": 200, "default": 2000, "deep": 20000}
MAX_SHRINK_EVALS = 600
RECHECKS = 2
CORPUS_CAP = 400
VACUOUS_BOTH_ERROR = 0.95
OUTPUT_KEYS_CAP = 10000


def digest(value: Any) -> str:
    return hashlib.sha256(codec.canonical_key(codec.encode(value)).encode()).hexdigest()[:16]


def _jdump(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=True, allow_nan=False, sort_keys=False)


class Pair:
    """One aligned pair with live workers on both sides."""

    def __init__(self, spec: dict, out_dir: str, seed: int | str | None = None):
        self.spec = spec
        self.name = spec["pair"]
        self.seed = int(seed) if seed is not None and str(seed).isdigit() else (
            derive(seed) if seed is not None else derive(spec.get("seed", "isomorph"), self.name))
        self.schema = spec["input"]
        self.pred = Predicate(spec.get("predicate"))
        self.stats = Stats()
        self.run_dir = os.path.join(out_dir, "runs", self.name)
        os.makedirs(self.run_dir, exist_ok=True)
        self.scratch = make_scratch()
        self.timeout_s = spec.get("timeout_ms", 5000) / 1000.0
        self.side_a = specmod.side_config(spec, "a")
        self.side_b = specmod.side_config(spec, "b")
        self.observe = bool(spec.get("observe_args"))
        self.wa = self._worker(self.side_a)
        self.wb = self._worker(self.side_b)
        self._cache: dict[str, tuple] = {}
        self.user_gen, self.user_mut, self.user_shrink = specmod.load_generator(spec)
        self.calls = 0

    def _worker(self, side: dict, timeout_s: float | None = None) -> Worker:
        return Worker(side, self.scratch, self.seed & 0xFFFFFFFF, timeout_s or self.timeout_s,
                      observe_args=self.observe)

    def close(self) -> None:
        self.wa.close()
        self.wb.close()
        shutil.rmtree(self.scratch, ignore_errors=True)

    # ------------------------------------------------------------ execution

    def _decode(self, side: dict, raw: dict) -> dict:
        o = {"status": raw["status"]}
        if raw["status"] == "ok":
            o["value"] = specmod.extract_result(side, codec.decode(raw["value"]))
        elif raw["status"] == "err":
            o["error"] = raw["error"]
        if "mutated" in raw:
            o["mutated"] = raw["mutated"]
        return o

    def run(self, value: Any, wa: Worker | None = None, wb: Worker | None = None,
            use_cache: bool = True, stats: Stats | None = None) -> tuple[dict, dict, Verdict]:
        key = codec.canonical_key(codec.encode(value))
        if use_cache and key in self._cache:
            return self._cache[key]
        wa, wb = wa or self.wa, wb or self.wb
        wa.send(specmod.build_payload(self.spec, self.side_a, value))  # both sides run concurrently
        wb.send(specmod.build_payload(self.spec, self.side_b, value))
        ra, rb = wa.recv(), wb.recv()
        self.calls += 1
        oa, ob = self._decode(self.side_a, ra), self._decode(self.side_b, rb)
        v = self.pred.compare_outcomes(oa, ob, stats)
        res = (oa, ob, v)
        if use_cache and len(self._cache) < 50000:
            self._cache[key] = res
        return res

    def fresh_run(self, value: Any, timeout_mult: float = 1.0) -> tuple[dict, dict, Verdict]:
        wa = self._worker(self.side_a, self.timeout_s * timeout_mult)
        wb = self._worker(self.side_b, self.timeout_s * timeout_mult)
        try:
            return self.run(value, wa, wb, use_cache=False)
        finally:
            wa.close()
            wb.close()

    # ------------------------------------------------------------ generation

    def gen_random(self, i: int, n: int) -> Any:
        rng = Rng.for_case(self.seed, self.name, "rand", i)
        size = 1 + (i * 24) // max(n, 1)
        if self.user_gen:
            return self.user_gen(rng, size, i)
        return schema.generate(self.schema, rng, size=size, edge_p=0.2)

    def structured_edges(self) -> Iterator[Any]:
        """Deterministic edge cases from the schema: each field at each of its
        edges with the others at a fixed baseline, list shapes at length
        boundaries, and list lengths around every int field (period-1/period/period+1)."""
        s = self.schema
        rng = Rng.for_case(self.seed, self.name, "edge", 0)
        if s["type"] == "ops":
            yield {"ctor": schema.generate(s.get("ctor", {"type": "tuple", "items": []}), rng, 3), "ops": []}
            for m, args in s.get("methods", {}).items():
                yield {"ctor": schema.generate(s.get("ctor", {"type": "tuple", "items": []}), rng, 3),
                       "ops": [[m, [schema.edges(a)[0] if schema.edges(a) else schema.generate(a, rng, 3) for a in args]]]}
            return
        if s["type"] != "record":
            yield from _value_edges(s, rng)
            return
        base = schema.generate(s, rng, size=6, edge_p=0.0)
        for k in s.get("optional", []):
            base.pop(k, None)
        fields = s["fields"]
        for k, fs in fields.items():
            for e in _value_edges(fs, rng):
                yield {**base, k: e}
        ints = {k: base[k] for k, fs in fields.items() if fs["type"] == "int" and k in base}
        lists = [k for k, fs in fields.items() if fs["type"] in ("list", "str")]
        for lk in lists:
            ls = fields[lk]
            lo, hi = ls.get("min_len", 0), ls.get("max_len", 12)
            for ik, iv in ints.items():
                for L in (iv - 1, iv, iv + 1, 2 * iv - 1, 2 * iv):
                    if lo <= L <= max(hi, 0) and L >= 0:
                        r = Rng.for_case(self.seed, self.name, f"edge-len-{lk}-{ik}", L)
                        if ls["type"] == "list":
                            val = [schema.generate(ls["items"], r, 6, edge_p=0.0) for _ in range(L)]
                        else:
                            val = "".join(r.choice(schema._alphabet(ls)) for _ in range(L))
                        yield {**base, lk: val}

    # ------------------------------------------------------------ search

    def fuzz(self, n: int, log: "CaseLog", findings: "Findings", features: "FeatureTable",
             progress: Callable[[str], None] | None = None) -> dict:
        t0 = time.monotonic()
        counts = {"edge": 0, "random": 0, "mutation": 0}
        novelty: set = set()
        corpus: list = []
        both_err = 0
        timeouts = 0
        uniq: set = set()
        outs: dict = {}
        i_global = log.next_index()

        def handle(value: Any, origin: str) -> None:
            nonlocal both_err, timeouts, i_global
            if not schema.conforms(self.schema, value) and not self.user_gen:
                return
            oa, ob, v = self.run(value, stats=self.stats)
            uniq.add(digest(value))
            if oa["status"] == "err" and ob["status"] == "err":
                both_err += 1
            ok = _output_key(oa)
            if ok in outs:
                outs[ok][0] += 1
            elif len(outs) < OUTPUT_KEYS_CAP:
                outs[ok] = [1, _output_preview(oa)]
            if "timeout" in (oa["status"], ob["status"]):
                timeouts += 1
            nk = _novelty_key(oa, ob, v)
            novel = nk not in novelty
            if novel:
                novelty.add(nk)
                if len(corpus) < CORPUS_CAP:
                    corpus.append(value)
            elif v.equal and v.max_ulp > 0 and len(corpus) < CORPUS_CAP:
                corpus.append(value)  # tolerance near-miss: worth mutating toward a split
            sig = v.signature(self.name)
            log.write(i_global, origin, value, oa, ob, v, sig, full=(not v.equal) or novel)
            features.add(value, sig or None)
            if not v.equal:
                findings.observe(sig, v, value, oa, ob, origin, i_global)
            i_global += 1

        # 1) structured edges (bounded share of the budget)
        edge_cap = max(20, n // 4)
        seen = set()
        for value in self.structured_edges():
            if counts["edge"] >= edge_cap:
                break
            key = digest(value)
            if key in seen:
                continue
            seen.add(key)
            handle(value, "edge")
            counts["edge"] += 1
        # 2) random + 3) novelty-guided mutation, interleaved 2:1
        remaining = max(0, n - counts["edge"])
        n_random = remaining - remaining // 3  # every 3rd slot goes to mutation; ramp sizes over the random share
        ri = mi = 0
        for j in range(remaining):
            if corpus and j % 3 == 2:
                rng = Rng.for_case(self.seed, self.name, "mut", mi)
                parent = corpus[rng.below(len(corpus))]
                child = parent
                if self.user_gen is None:
                    for _ in range(1 + rng.below(3)):
                        child = schema.mutate(self.schema, child, rng, size=8)
                elif self.user_mut is not None:
                    try:
                        child = self.user_mut(rng, parent)
                    except Exception:  # a user hook that can't handle this parent (e.g. a schema edge)
                        child = self.user_gen(rng, 1 + rng.below(24), mi)
                else:
                    # a generator with no mutate(): a fresh sample beats re-running the parent
                    child = self.user_gen(rng, 1 + rng.below(24), mi)
                handle(child, "mutation")
                counts["mutation"] += 1
                mi += 1
            else:
                handle(self.gen_random(ri, n_random), "random")
                counts["random"] += 1
                ri += 1
            if progress and (j + 1) % 1000 == 0:
                progress(f"{self.name}: {j + 1 + counts['edge']}/{n} cases, {len(findings.items)} signatures")
        dt = time.monotonic() - t0
        total = sum(counts.values())
        return {"cases": total, "unique": len(uniq), "by_origin": counts, "both_error": both_err, "timeouts": timeouts,
                "seconds": round(dt, 3), "cases_per_sec": round(total / dt, 1) if dt else None,
                "corpus": len(corpus), "novel_behaviors": len(novelty), "outputs": _output_stats(outs, total)}

    # ------------------------------------------------------------ shrink

    def shrink(self, value: Any, sig: str, max_evals: int = MAX_SHRINK_EVALS) -> tuple[Any, int]:
        """Greedy delta-debugging to a fixpoint, preserving the signature.

        With a custom generator the schema can't be trusted to describe valid
        inputs, so candidates come from the generator's own `shrink(value)` if it
        defines one, else from deleting list chunks only (never rewriting a value,
        so per-record invariants such as high >= low survive)."""
        if self.user_gen:
            cands = self.user_shrink or _chunk_deletions
        else:
            cands = lambda v: schema.shrink_candidates(self.schema, v)  # noqa: E731
        best = value
        best_rank = (schema.size_of(value), len(codec.canonical_key(codec.encode(value))))
        evals = 0
        improved = True
        while improved and evals < max_evals:
            improved = False
            for cand in _guarded(cands(best)):
                if evals >= max_evals:
                    break
                rank = (schema.size_of(cand), len(codec.canonical_key(codec.encode(cand))))
                if rank >= best_rank:
                    continue
                evals += 1
                _, _, v = self.run(cand)
                if not v.equal and v.signature(self.name) == sig:
                    best, best_rank = cand, rank
                    improved = True
                    break
        return best, evals

    # ------------------------------------------------------------ recheck

    def recheck(self, value: Any, sig: str, timeout_class: bool) -> dict:
        """Re-run in fresh workers. A divergence must reproduce every time."""
        results = []
        for k in range(RECHECKS):
            oa, ob, v = self.fresh_run(value, timeout_mult=2.0 if timeout_class else 1.0)
            results.append(v.signature(self.name) if not v.equal else "")
        if all(r == sig for r in results):
            status = "confirmed"
        elif all(r == "" for r in results):
            status = "not-reproduced"
        else:
            status = "flaky"
        return {"status": status, "runs": len(results), "matched": sum(r == sig for r in results)}

    # ------------------------------------------------------------ boundary map

    def boundaries(self, value: Any, sig: str, max_leaves: int = 6, per_dir: int = 40) -> list[dict]:
        """For each numeric leaf of a shrunk repro, walk outward from the split
        and bisect to the adjacent (split, agree) pair. Labelled 'observed':
        only exhaustive enumeration proves anything."""
        out = []
        for path, ls, lv in _numeric_leaves(self.schema, value)[:max_leaves]:
            entry = {"path": _fmt_path(path), "value": lv}
            for direction in (-1, 1):
                r = self._walk(value, path, ls, lv, direction, sig, per_dir)
                if r:
                    entry["down" if direction < 0 else "up"] = r
            if "down" in entry or "up" in entry:
                out.append(entry)
        return out

    def _diverges(self, value: Any, sig: str) -> bool:
        _, _, v = self.run(value)
        return (not v.equal) and v.signature(self.name) == sig

    def _walk(self, value, path, ls, lv, direction, sig, budget) -> dict | None:
        is_float = ls["type"] == "float"
        if is_float and (not isinstance(lv, float) or not math.isfinite(lv) or lv == 0.0):
            return None  # -0.0 and 0.0 share an ordinal; a walk from zero would report an unexecuted point
        to_k = _float_to_ord if is_float else (lambda x: x)
        from_k = _ord_to_float if is_float else (lambda k: k)
        k0 = to_k(float(lv) if is_float else lv)
        split_k, agree_k = k0, None
        step = 1
        evals = 0
        while evals < budget // 2:
            k = k0 + direction * step
            cand = from_k(k)
            if cand is None or not schema.conforms(ls, cand):
                break
            evals += 1
            if self._diverges(_set_path(value, path, cand), sig):
                split_k = k
                step *= 2
            else:
                agree_k = k
                break
        if agree_k is None:
            return {"split_through": from_k(split_k), "agree": None, "evals": evals,
                    "note": "split persists to the edge of the probed range"}
        lo, hi = sorted((split_k, agree_k))
        while hi - lo > 1 and evals < budget:  # bisect between split and agree
            mid = (lo + hi) // 2
            evals += 1
            d = self._diverges(_set_path(value, path, from_k(mid)), sig)
            if (d and split_k < agree_k) or (not d and split_k > agree_k):
                lo = mid
            else:
                hi = mid
        s_k, a_k = (lo, hi) if split_k < agree_k else (hi, lo)
        exact = abs(s_k - a_k) == 1
        # monotonicity spot-check inside the split interval
        consistent = True
        span = sorted((k0, s_k))
        if span[1] - span[0] > 2:
            rng = Rng.for_case(self.seed, self.name, f"bnd-{_fmt_path(path)}-{direction}", 0)
            for _ in range(4):
                kk = rng.randint(span[0], span[1])
                cand = from_k(kk)
                if cand is not None and not self._diverges(_set_path(value, path, cand), sig):
                    consistent = False
                    break
        return {"last_split": from_k(s_k), "first_agree": from_k(a_k), "adjacent": exact,
                "monotone_sample": consistent, "evals": evals}

    # ------------------------------------------------------------ probe

    def probe(self, n: int = 24) -> dict:
        """Self-consistency: each side vs itself (warm twice, then fresh).
        Disagreement means the side is nondeterministic or stateful, and
        any verdict on this pair would be UNVERIFIABLE."""
        values = []
        for i, v in enumerate(self.structured_edges()):
            if i >= n // 2:
                break
            values.append(v)
        for i in range(n - len(values)):
            values.append(self.gen_random(i, n))
        problems = []
        exact = Predicate({**(self.spec.get("predicate") or {}), "float": "exact", "errors": "typed"})
        t0 = time.monotonic()
        for which, side, warm in (("a", self.side_a, self.wa), ("b", self.side_b, self.wb)):
            fresh = self._worker(side)
            try:
                for v in values:
                    p = specmod.build_payload(self.spec, side, v)
                    r1 = self._decode(side, warm.call(p))
                    r2 = self._decode(side, warm.call(p))
                    r3 = self._decode(side, fresh.call(p))
                    for label, x, y in (("warm-repeat", r1, r2), ("fresh-vs-warm", r1, r3)):
                        verdict = exact.compare_outcomes(x, y)
                        if not verdict.equal:
                            problems.append({"side": which, "check": label, "input": codec.encode(v),
                                             "detail": f"{verdict.diff_class} at {verdict.path}: {verdict.detail}"})
                            break
            finally:
                fresh.close()
        dt = time.monotonic() - t0
        return {"inputs": len(values), "self_consistent": not problems, "problems": problems[:10],
                "seconds": round(dt, 3)}

    # ------------------------------------------------------------ enumeration

    def enumerate_domain(self, name: str, cap: int, log: "CaseLog", findings: "Findings",
                         dom: dict | None = None) -> dict:
        dom = dom if dom is not None else (self.spec.get("domains") or {}).get(name)
        if dom is None:
            raise specmod.SpecError(f"no domain {name!r} in spec")
        size = schema.domain_size(dom, cap)
        if size is None:
            return {"domain": name, "status": "refused", "reason": f"domain is infinite or larger than cap {cap}",
                    "schema": dom}
        h = hashlib.sha256()
        equal = 0
        diverged = 0
        nonterminal = 0
        both_error = 0
        i_global = log.next_index()
        for value in schema.enumerate_all(dom):
            h.update(codec.canonical_key(codec.encode(value)).encode())
            oa, ob, v = self.run(value, stats=self.stats)
            sig = v.signature(self.name)
            log.write(i_global, f"enum:{name}", value, oa, ob, v, sig, full=not v.equal)
            if "timeout" in (oa["status"], ob["status"]) or "crash" in (oa["status"], ob["status"]):
                nonterminal += 1  # wall-clock outcome: neither agreement nor divergence
                if not v.equal:
                    findings.observe(sig, v, value, oa, ob, f"enum:{name}", i_global)
            elif v.equal:
                equal += 1
                if oa["status"] == "err" and ob["status"] == "err":
                    both_error += 1
            else:
                diverged += 1
                findings.observe(sig, v, value, oa, ob, f"enum:{name}", i_global)
            i_global += 1
        if diverged:
            status = "diverged"
        elif nonterminal:
            status = "incomplete"
        elif size and both_error / size >= VACUOUS_BOTH_ERROR:
            status = "vacuous"  # every input errors on both sides: agreement says nothing
        else:
            status = "proven"
        return {"domain": name, "status": status, "size": size, "equal": equal, "diverged": diverged,
                "nonterminal": nonterminal, "both_error": both_error, "inputs_sha256": h.hexdigest(), "schema": dom,
                "predicate": self.pred.describe()}

    # ------------------------------------------------------------ attacks

    def attack(self, attacks: list[dict], log: "CaseLog", findings: "Findings") -> list[dict]:
        out = []
        i_global = log.next_index()
        for n, atk in enumerate(attacks, 1):
            hid = str(atk.get("id") or f"H{n:02d}")
            value = atk.get("input")
            in_domain = schema.conforms(self.schema, value)
            oa, ob, v = self.run(value, stats=self.stats)
            sig = v.signature(self.name)
            status_a, status_b = oa["status"], ob["status"]
            if status_a in ("timeout", "crash") or status_b in ("timeout", "crash"):
                outcome = "error"
            elif not v.equal:
                outcome = "split"
            elif status_a == "err" and status_b == "err":
                outcome = "both_error"
            else:
                outcome = "held"
            if not in_domain:
                outcome += "+out_of_domain"
            pred = atk.get("predicted") or {}
            right = None
            if outcome.startswith("split") and pred.get("diff_class"):
                right = pred["diff_class"] == v.diff_class and (
                    not pred.get("path") or _path_match(pred["path"], v.path))
            rec = {"id": hid, "pair": self.name, "hypothesis": atk.get("hypothesis", ""),
                   "predicted": pred or None, "expected_split": atk.get("expected_split"),
                   "input_digest": digest(value), "outcome": outcome, "in_domain": in_domain,
                   "sig": sig or None, "diff_class": v.diff_class or None, "path": v.path if not v.equal else None,
                   "right_reason": right, "a": _summ(oa), "b": _summ(ob)}
            out.append(rec)
            log.write(i_global, f"attack:{hid}", value, oa, ob, v, sig, full=True)
            if not v.equal:
                findings.observe(sig, v, value, oa, ob, f"attack:{hid}", i_global)
            i_global += 1
        return out


# ---------------------------------------------------------------- helpers

def _value_edges(s: dict, rng: Rng) -> Iterator[Any]:
    t = s["type"]
    if t == "list":
        lo, hi = s.get("min_len", 0), s.get("max_len", 12)
        items = s["items"]
        ie = schema.edges(items) or [schema.generate(items, rng, 3, 0.0)]
        if lo == 0:
            yield []
        for e in ie[:24]:
            if lo <= 1 <= hi:
                yield [e]
        for e in ie[:10]:
            for n in (2, 3):
                if lo <= n <= hi:
                    yield [e] * n  # ties
        for L in sorted({lo, lo + 1, hi - 1, hi, 2, 3}):
            if lo <= L <= hi and L >= 0:
                base = [schema.generate(items, Rng.for_case(0, "len", str(L), k), 5, 0.0) for k in range(L)]
                yield base
                if L >= 2:
                    for e in ie[:6]:  # an edge value at the start, middle, end
                        for pos in (0, L // 2, L - 1):
                            yield base[:pos] + [e] + base[pos + 1:]
        return
    if t == "tuple":
        base = [schema.generate(x, rng, 4, 0.0) for x in s["items"]]
        for i, x in enumerate(s["items"]):
            for e in schema.edges(x)[:12]:
                yield base[:i] + [e] + base[i + 1:]
        return
    if t == "record":
        base = schema.generate(s, rng, 4, 0.0)
        for k, x in s["fields"].items():
            for e in list(_value_edges(x, rng))[:20]:
                yield {**base, k: e}
        return
    e = schema.edges(s)
    if e:
        yield from e
    else:
        for k in range(8):
            yield schema.generate(s, Rng.for_case(0, "edge", t, k), 4, 0.5)


def _novelty_key(oa: dict, ob: dict, v: Verdict) -> tuple:
    def shape(o: dict) -> str:
        if o["status"] != "ok":
            return o["status"] + ":" + (o.get("error", {}).get("type", "") if o["status"] == "err" else "")
        return _shape(o["value"], 2)

    return (shape(oa), shape(ob), v.equal, v.diff_class)


def _shape(x: Any, depth: int) -> str:
    k = kind(x)
    if depth <= 0:
        return k
    if isinstance(x, (list, tuple)):
        n = len(x)
        b = 0 if n == 0 else n.bit_length()
        inner = _shape(x[0], depth - 1) if x else ""
        return f"{k}{b}<{inner}>"
    if isinstance(x, dict):
        return k + "{" + ",".join(sorted(str(kk) for kk in x)[:8]) + "}"
    if k == "num" and isinstance(x, (int, float)):
        if x == 0:
            return "zero"
        return "neg" if x < 0 else "pos"
    return k


def _summ(o: dict) -> str:
    if o["status"] == "ok":
        return codec.pretty(o["value"], 160)
    if o["status"] == "err":
        return f"<throws {o['error'].get('type')}: {o['error'].get('message', '')[:100]}>"
    return f"<{o['status']}>"


def _numeric_leaves(s: dict, v: Any, path: tuple = ()) -> list:
    t = s["type"]
    if t in ("int", "float"):
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return [(path, s, v)]
        return []
    out = []
    if t == "record" and isinstance(v, dict):
        for k, fs in s["fields"].items():
            if k in v:
                out += _numeric_leaves(fs, v[k], path + (k,))
    elif t == "list" and isinstance(v, list):
        for i, x in enumerate(v):
            out += _numeric_leaves(s["items"], x, path + (i,))
    elif t == "tuple" and isinstance(v, list):
        for i, (fs, x) in enumerate(zip(s["items"], v)):
            out += _numeric_leaves(fs, x, path + (i,))
    elif t == "nullable" and v is not None:
        out += _numeric_leaves(s["inner"], v, path)
    return out


def _set_path(v: Any, path: tuple, new: Any) -> Any:
    if not path:
        return new
    head, rest = path[0], path[1:]
    if isinstance(v, dict):
        return {**v, head: _set_path(v[head], rest, new)}
    out = list(v)
    out[head] = _set_path(v[head], rest, new)
    return out


def _fmt_path(path: tuple) -> str:
    s = "$"
    for p in path:
        s += f"[{p}]" if isinstance(p, int) else f".{p}"
    return s


def _float_to_ord(x: float) -> int:
    i = struct.unpack("<q", struct.pack("<d", x))[0]
    return i if i >= 0 else -(i & 0x7FFFFFFFFFFFFFFF)


def _ord_to_float(k: int) -> float | None:
    if k >= 0:
        if k >= 0x7FF0000000000000:
            return None
        return struct.unpack("<d", struct.pack("<q", k))[0]
    m = -k
    if m >= 0x7FF0000000000000:
        return None
    return struct.unpack("<d", struct.pack("<q", m | -0x8000000000000000))[0]


def _path_match(pattern: str, path: str) -> bool:
    import re

    rx = re.escape(pattern).replace(r"\[\*\]", r"\[\d+\]")
    return re.fullmatch(rx, path) is not None


# ---------------------------------------------------------------- evidence stores

class CaseLog:
    """Append-only log of executed cases. Full records for non-equal and
    novel cases; digests for the rest (regenerable from the seed)."""

    def __init__(self, run_dir: str):
        self.path = os.path.join(run_dir, "cases.jsonl")
        self._n = 0
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self._n = sum(1 for _ in f)
        self._f = open(self.path, "a", encoding="utf-8")

    def next_index(self) -> int:
        return self._n

    def write(self, i: int, origin: str, value: Any, oa: dict, ob: dict, v: Verdict, sig: str, full: bool) -> None:
        rec: dict = {"i": i, "origin": origin, "digest": digest(value), "eq": v.equal}
        if sig:
            rec["sig"] = sig
        if full:
            rec["input"] = codec.encode(value)
            rec["a"] = _enc_outcome(oa)
            rec["b"] = _enc_outcome(ob)
            if not v.equal:
                rec["diff"] = {"class": v.diff_class, "path": v.path, "detail": v.detail}
        self._f.write(_jdump(rec) + "\n")
        self._n += 1

    def close(self) -> None:
        self._f.close()


def _guarded(it: Iterator[Any]) -> Iterator[Any]:
    """Stop quietly if a user shrink hook raises: shrinking is best-effort."""
    try:
        yield from it
    except Exception:
        return


def _chunk_deletions(v: Any) -> Iterator[Any]:
    """Shrink candidates that only delete list elements: for every list in the
    value (largest first), drop halves, then quarters, ... then single elements,
    trying the front of each list first (time series decide at the end)."""
    lists: list = []

    def walk(x: Any, path: tuple) -> None:
        if isinstance(x, list):
            lists.append((len(x), path))
            for i, y in enumerate(x):
                walk(y, path + (i,))
        elif isinstance(x, dict):
            for k, y in x.items():
                walk(y, path + (k,))

    def replace(x: Any, path: tuple, new: Any) -> Any:
        if not path:
            return new
        head, rest = path[0], path[1:]
        if isinstance(x, list):
            return x[:head] + [replace(x[head], rest, new)] + x[head + 1:]
        return {**x, head: replace(x[head], rest, new)}

    def get(x: Any, path: tuple) -> Any:
        for p in path:
            x = x[p]
        return x

    walk(v, ())
    for n, path in sorted(lists, key=lambda t: -t[0]):
        lst = get(v, path)
        chunk = n // 2
        while chunk >= 1:
            for start in range(0, n - chunk + 1, chunk):
                yield replace(v, path, lst[:start] + lst[start + chunk:])
            chunk //= 2


def _output_key(o: dict) -> str:
    """Class of one side's outcome, for output-diversity accounting."""
    if o["status"] == "ok":
        return "ok:" + digest(o["value"])
    if o["status"] == "err":
        return "err:" + str((o.get("error") or {}).get("type", "?"))
    return o["status"]


def _output_stats(outs: dict, total: int) -> dict:
    """How varied side A's outputs were. A pair whose cases nearly all return
    the same answer (e.g. `null`) is barely exercised, however many ran."""
    if not outs or not total:
        return {"distinct": 0, "top_share": 0.0}
    top_key, (top_n, top_preview) = max(outs.items(), key=lambda kv: (kv[1][0], kv[0]))
    return {"distinct": len(outs), "distinct_capped": len(outs) >= OUTPUT_KEYS_CAP,
            "top_share": round(top_n / total, 4), "top_count": top_n, "top_output": top_preview}


def _output_preview(o: dict, width: int = 60) -> str:
    if o["status"] == "ok":
        t = codec.pretty(o["value"])
    elif o["status"] == "err":
        t = "raises " + str((o.get("error") or {}).get("type", "?"))
    else:
        t = o["status"]
    return t if len(t) <= width else t[: width - 1] + "…"


def _enc_outcome(o: dict) -> dict:
    r = {"status": o["status"]}
    if o["status"] == "ok":
        r["value"] = codec.encode(o["value"])
    elif o["status"] == "err":
        r["error"] = o["error"]
    if "mutated" in o:
        r["mutated"] = o["mutated"]
    return r


def dec_outcome(r: dict) -> dict:
    o = {"status": r["status"]}
    if r["status"] == "ok":
        o["value"] = codec.decode(r["value"])
    elif r["status"] == "err":
        o["error"] = r["error"]
    if "mutated" in r:
        o["mutated"] = r["mutated"]
    return o


class Findings:
    """Divergence clusters keyed by signature, merged across commands."""

    def __init__(self, run_dir: str):
        self.path = os.path.join(run_dir, "findings.json")
        self.items: dict[str, dict] = {}
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.items = json.load(f)

    def observe(self, sig: str, v: Verdict, value: Any, oa: dict, ob: dict, origin: str, i: int) -> None:
        it = self.items.get(sig)
        if it is None:
            it = self.items[sig] = {
                "sig": sig, "diff_class": v.diff_class, "path": v.path, "kind_a": v.kind_a, "kind_b": v.kind_b,
                "first_case": i, "first_origin": origin, "count": 0, "origins": {},
                "example": {"input": codec.encode(value), "a": _enc_outcome(oa), "b": _enc_outcome(ob),
                            "detail": v.detail},
            }
        it["count"] += 1
        fam = origin.split(":")[0] if not origin.startswith("attack:") else origin
        it["origins"][fam] = it["origins"].get(fam, 0) + 1

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.items, f, indent=1, ensure_ascii=True, allow_nan=False)
        os.replace(tmp, self.path)


class FeatureTable:
    """Counts of input features among agreeing cases and per signature."""

    def __init__(self, existing: dict | None = None):
        self.t: dict = existing or {"agree": {"_n": 0}}

    def add(self, value: Any, sig: str | None) -> None:
        bucket = self.t.setdefault(sig or "agree", {"_n": 0})
        bucket["_n"] += 1
        for f in schema.features(value):
            bucket[f] = bucket.get(f, 0) + 1

    def characterize(self, sig: str, min_lift: float = 0.5) -> list[dict]:
        """Features over-represented in a cluster vs agreeing cases. Raw counts only."""
        div = self.t.get(sig)
        agree = self.t.get("agree", {"_n": 0})
        if not div or not div["_n"]:
            return []
        out = []
        for f in schema.FEATURES:
            dn, an = div.get(f, 0), agree.get(f, 0)
            pd = dn / div["_n"]
            pa = an / agree["_n"] if agree["_n"] else 0.0
            if pd - pa >= min_lift or (pd == 1.0 and pa < 0.5):
                out.append({"feature": f, "divergent": f"{dn}/{div['_n']}", "agreeing": f"{an}/{agree['_n']}"})
        return out


def load_json(path: str, default: Any = None) -> Any:
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path: str, obj: Any) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, ensure_ascii=True, allow_nan=False)
    os.replace(tmp, path)
