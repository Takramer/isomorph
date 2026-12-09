"""Orchestration shared by CLI commands: open a pair, run a stage, triage
new findings (shrink -> recheck in fresh workers -> boundary map ->
feature characterization -> repro file), and persist evidence."""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any, Callable

from . import codec, schema
from . import spec as specmod
from .engine import (BUDGETS, CaseLog, FeatureTable, Findings, Pair, _enc_outcome, digest, load_json,
                     save_json)

FORBIDDEN_PATH_PARTS = ("RobinhoodAgent", "TradingRuntime")


def out_meta(out: str) -> dict:
    return load_json(os.path.join(out, "meta.json"), {}) or {}


def resolve_seed(out: str, spec: dict, cli_seed: str | None) -> str:
    if cli_seed is not None:
        return str(cli_seed)
    if spec.get("seed") is not None:
        return str(spec["seed"])
    m = out_meta(out)
    if m.get("seed") is not None:
        return str(m["seed"])
    return "isomorph-default"


def guard_paths(spec: dict) -> None:
    for which in ("a", "b"):
        side = specmod.side_config(spec, which)
        for p in (side["root"], os.path.realpath(side["root"]),
                  os.path.realpath(os.path.join(side["root"], side["module"]))):
            if any(part in p for part in FORBIDDEN_PATH_PARTS):
                raise specmod.SpecError(f"{which}: {p} is live-money code and is never an execution target")


class Session:
    """A pair plus its evidence stores, opened for one command."""

    def __init__(self, spec_path: str, out: str, seed: str | None = None,
                 log: Callable[[str], None] = lambda s: None):
        self.spec = specmod.load(spec_path)
        guard_paths(self.spec)
        self.out = out
        self.seed_text = resolve_seed(out, self.spec, seed)
        self.pair = Pair(self.spec, out, self.seed_text)
        self.dir = self.pair.run_dir
        self.cases = CaseLog(self.dir)
        self.findings = Findings(self.dir)
        self.summary = load_json(os.path.join(self.dir, "summary.json"), {}) or {}
        self.features = FeatureTable(self.summary.get("features"))
        self.log = log
        m = specmod.manifest(self.spec)
        m["seed"] = self.seed_text
        m["seed_int"] = str(self.pair.seed)
        prev = load_json(os.path.join(self.dir, "manifest.json"))
        if prev and {k: prev.get(k) for k in m} != m and self.cases.next_index() > 0:
            # evidence from a different spec/target/engine/seed must not merge silently
            self.summary.setdefault("warnings", [])
            msg = "manifest changed since earlier evidence in this run dir (spec, targets, engine or seed differ)"
            if msg not in self.summary["warnings"]:
                self.summary["warnings"].append(msg)
        save_json(os.path.join(self.dir, "manifest.json"), m)
        saved = {k: v for k, v in self.spec.items() if not k.startswith("_")}
        for which in ("a", "b"):  # absolute roots: the run dir must stand on its own
            saved[which] = {**saved[which], "root": specmod.side_config(self.spec, which)["root"]}
        if saved.get("generator"):
            saved["generator"] = os.path.join(self.spec["_dir"], saved["generator"])
        saved["source_spec"] = self.spec["_path"]
        save_json(os.path.join(self.dir, "spec.json"), saved)

    def close(self) -> None:
        try:
            self.summary["features"] = self.features.t
            self.summary["ulp"] = _merge_ulp(self.summary.get("ulp"), self.pair.stats.to_json())
            self.summary["predicate"] = self.pair.pred.describe()
            save_json(os.path.join(self.dir, "summary.json"), self.summary)
            self.findings.save()
        finally:  # never leak worker processes, even if saving evidence fails
            self.cases.close()
            self.pair.close()

    # ---------------------------------------------------------- stages

    def probe(self) -> dict:
        r = self.pair.probe()
        save_json(os.path.join(self.dir, "probe.json"), r)
        self.summary["probe"] = {"self_consistent": r["self_consistent"], "inputs": r["inputs"]}
        return r

    def fuzz(self, budget: str | None, cases: int | None) -> dict:
        n = cases if cases else BUDGETS.get(budget or "default", 2000)
        size = None if self.pair.user_gen else schema.domain_size(self.spec["input"], cap=n)
        if size is not None and size <= n:
            # the whole declared input space fits in the budget: enumerate it instead of sampling
            self.log(f"{self.pair.name}: input domain has {size} values <= budget {n}; enumerating all of it")
            self.enumerate("input", n, dom=self.spec["input"])
            self.summary.setdefault("fuzz", {"cases": 0, "by_origin": {}, "both_error": 0, "timeouts": 0})
            self.summary["fuzz"]["note"] = "input domain enumerated exhaustively instead of sampled"
            return self.summary["fuzz"]
        r = self.pair.fuzz(n, self.cases, self.findings, self.features, progress=self.log)
        prev = self.summary.get("fuzz")
        if prev:  # accumulate across invocations
            r.pop("unique", None)  # distinct-input count is per invocation; can't be summed
            for k in ("cases", "both_error", "timeouts"):
                r[k] = r.get(k, 0) + prev.get(k, 0)
            for k, v in prev.get("by_origin", {}).items():
                r["by_origin"][k] = r["by_origin"].get(k, 0) + v
            r["invocations"] = prev.get("invocations", 1) + 1
        r["budget"] = budget or ("custom" if cases else "default")
        self.summary["fuzz"] = r
        return r

    def enumerate(self, domain: str, cap: int, dom: dict | None = None) -> dict:
        r = self.pair.enumerate_domain(domain, cap, self.cases, self.findings, dom=dom)
        save_json(os.path.join(self.dir, f"enum-{domain}.json"), r)
        self.summary.setdefault("enumerations", {})[domain] = {k: r.get(k) for k in
                                                               ("status", "size", "equal", "diverged", "reason")}
        return r

    def attack(self, attacks_path: str) -> list[dict]:
        attacks = []
        with open(attacks_path, encoding="utf-8") as f:
            for ln, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    a = json.loads(line)
                except json.JSONDecodeError as e:
                    raise specmod.SpecError(f"{attacks_path}:{ln}: invalid JSON: {e}") from None
                if a.get("pair") not in (None, self.pair.name):
                    continue
                if "input" in a:
                    a["input"] = codec.decode(a["input"])  # attacks may use tagged values ({"$float": "nan"})
                attacks.append(a)
        recs = self.pair.attack(attacks, self.cases, self.findings)
        path = os.path.join(self.dir, "attack-log.jsonl")
        existing = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        r = json.loads(line)
                        existing[r["id"]] = r
        for r in recs:
            existing[r["id"]] = r  # re-running an attack id replaces its record
        with open(path, "w", encoding="utf-8") as f:
            for r in existing.values():
                f.write(json.dumps(r, ensure_ascii=True) + "\n")
        return recs

    def triage(self, map_boundaries: bool = True, force: bool = False) -> list[dict]:
        done = []
        for sig, it in sorted(self.findings.items.items(), key=lambda kv: kv[1]["first_case"]):
            if it.get("triaged") and not force:
                continue
            ex_input = codec.decode(it["example"]["input"])
            timeout_class = it["diff_class"] in ("timeout", "crash")
            if timeout_class:
                shrunk, evals = ex_input, 0
            else:
                shrunk, evals = self.pair.shrink(ex_input, sig)
            rc = self.pair.recheck(shrunk, sig, timeout_class)
            if timeout_class:
                status = "unverifiable"
                what = "timed out" if it["diff_class"] == "timeout" else "crashed"
                reason = f"one side {what} (rechecked at 2x timeout); wall-clock outcomes are never counted as divergence"
            elif rc["status"] == "confirmed":
                status, reason = "confirmed", None
            elif rc["status"] == "flaky":
                status, reason = "unverifiable", "did not reproduce consistently in fresh workers (state or nondeterminism)"
            else:
                status, reason = "unverifiable", "did not reproduce in fresh workers (state-dependent)"
            oa, ob, v = self.pair.run(shrunk)
            it["shrunk"] = {"input": codec.encode(shrunk), "a": _enc_outcome(oa), "b": _enc_outcome(ob),
                            "detail": v.detail, "path": v.path, "evals": evals, "digest": digest(shrunk)}
            it["recheck"] = rc
            it["status"] = status
            if reason:
                it["reason"] = reason
            if map_boundaries and status == "confirmed":
                it["boundaries"] = self.pair.boundaries(shrunk, sig)
            it["features"] = self.features.characterize(sig)
            it["triaged"] = True
            if status == "confirmed":
                it["repro"] = self.write_repro(sig, it)
            done.append(it)
            self.log(f"{self.pair.name}: {sig} {it['diff_class']} at {it['path']} -> {status}")
        return done

    def write_repro(self, sig: str, it: dict) -> str:
        rdir = os.path.join(self.out, "repros")
        os.makedirs(rdir, exist_ok=True)
        slug = f"{self.pair.name}-{it['diff_class']}-{sig[:8]}"
        path = os.path.join(rdir, slug + ".json")
        rel_spec = os.path.relpath(os.path.join(self.dir, "spec.json"), self.out)
        repro = {
            "pair": self.pair.name, "sig": sig, "spec": rel_spec,
            "spec_abs": self.spec["_path"],
            "predicate": self.pair.pred.describe(),
            "input": it["shrunk"]["input"],
            "observed": {"a": it["shrunk"]["a"], "b": it["shrunk"]["b"], "diff_class": it["diff_class"],
                         "path": it["shrunk"]["path"], "detail": it["shrunk"]["detail"]},
            "rerun": f"python3 -m isomorph repro {os.path.relpath(path, self.out)} --out {self.out}",
        }
        save_json(path, repro)
        return os.path.relpath(path, self.out)


def _merge_ulp(prev: dict | None, cur: dict) -> dict:
    if not prev:
        return cur
    hist = dict(prev.get("ulp_hist_log2", {}))
    for k, v in cur.get("ulp_hist_log2", {}).items():
        hist[k] = hist.get(k, 0) + v
    return {"compared_floats": prev.get("compared_floats", 0) + cur["compared_floats"],
            "exact_mismatch": prev.get("exact_mismatch", 0) + cur["exact_mismatch"],
            "max_ulp": max(prev.get("max_ulp", 0), cur["max_ulp"]),
            "ulp_hist_log2": dict(sorted(hist.items(), key=lambda kv: int(kv[0])))}


def git_info(path: str) -> dict:
    def g(*args: str) -> str | None:
        try:
            r = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, timeout=20)
            return r.stdout.strip() if r.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None

    head = g("rev-parse", "HEAD")
    status = g("status", "--porcelain")
    return {"path": os.path.abspath(path), "git": head is not None, "head": head,
            "clean": (status == "") if status is not None else None, "dirty_files": (status or "").splitlines()[:20]}


def replay_repro(repro_path: str, out: str) -> dict:
    repro = load_json(repro_path)
    spec_path = repro.get("spec_abs")
    if not spec_path or not os.path.exists(spec_path):
        spec_path = os.path.join(out, repro["spec"])
    spec = specmod.load(spec_path)
    guard_paths(spec)
    pair = Pair(spec, out, resolve_seed(out, spec, None))
    try:
        oa, ob, v = pair.fresh_run(codec.decode(repro["input"]))
        sig = v.signature(pair.name)
        return {"reproduced": (not v.equal) and sig == repro["sig"], "equal": v.equal, "sig": sig or None,
                "expected_sig": repro["sig"], "diff_class": v.diff_class or None, "path": v.path if not v.equal else None,
                "a": _enc_outcome(oa), "b": _enc_outcome(ob), "detail": v.detail}
    finally:
        pair.close()
