"""REPORT.md + report.json, built only from engine-written evidence.

Model-written judgement (root cause, severity, blast radius, contract
findings, the UNVERIFIABLE boundary) comes from annotations.json and is
labelled "model-asserted"; any file:line it cites is checked to exist.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
from typing import Any

from . import codec, schema
from .engine import dec_outcome, load_json, save_json
from .predicates import Predicate

TRUST_RULE = ("DIVERGENCE findings are self-proving — run the repro. NO-DIVERGENCE verdicts are "
              "evidence graded by the budget above, not proof.")
VACUOUS_BOTH_ERROR = 0.95
WARN_BOTH_ERROR = 0.5
VACUOUS_SAME_OUTPUT = 0.95  # one output on >= this share of fuzz cases: agreement is barely exercised
WARN_SAME_OUTPUT = 0.8


def pair_dirs(out: str) -> list[str]:
    root = os.path.join(out, "runs")
    if not os.path.isdir(root):
        return []
    return sorted(os.path.join(root, d) for d in os.listdir(root) if os.path.isdir(os.path.join(root, d)))


def read_attacks(d: str) -> list[dict]:
    p = os.path.join(d, "attack-log.jsonl")
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def read_cases(d: str):
    p = os.path.join(d, "cases.jsonl")
    if not os.path.exists(p):
        return
    with open(p, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


# ------------------------------------------------------------------ verdicts

def pair_verdict(d: str) -> dict:
    name = os.path.basename(d)
    summary = load_json(os.path.join(d, "summary.json"), {}) or {}
    findings = load_json(os.path.join(d, "findings.json"), {}) or {}
    probe = load_json(os.path.join(d, "probe.json"))
    attacks = read_attacks(d)
    fuzz = summary.get("fuzz") or {}
    enums = {}
    for fn in sorted(os.listdir(d)):
        if fn.startswith("enum-") and fn.endswith(".json"):
            e = load_json(os.path.join(d, fn))
            enums[e["domain"]] = e
    confirmed = [f for f in findings.values() if f.get("status") == "confirmed"]
    enum_both = sum(e.get("both_error", 0) for e in enums.values())
    enum_size = sum(e.get("size", 0) or 0 for e in enums.values() if e.get("status") != "refused")
    unver = [f for f in findings.values() if f.get("status") == "unverifiable"]
    untriaged = [f for f in findings.values() if not f.get("triaged")]
    reasons = []
    warnings = list(summary.get("warnings", []))
    cases = fuzz.get("cases", 0)
    both_err_rate = (fuzz.get("both_error", 0) / cases) if cases else 0.0

    if probe and not probe.get("self_consistent"):
        verdict = "UNVERIFIABLE"
        p = probe["problems"][0]
        reasons.append(f"side {p['side'].upper()} disagrees with itself ({p['check']}): {p['detail']}")
        # a split between two sides means nothing when one side can't agree with itself
        for f in confirmed:
            unver.append({**f, "status": "unverifiable",
                          "reason": "pair is nondeterministic (probe failed); this split may be noise"})
        confirmed = []
    elif confirmed:
        verdict = "DIVERGENCE"
    elif untriaged:
        verdict = "UNVERIFIABLE"
        reasons.append(f"{len(untriaged)} divergence signature(s) were logged but never shrunk and rechecked; "
                       "run `isomorph triage` before reading a verdict")
    elif not cases and not enums and not attacks and not confirmed:
        verdict = "UNVERIFIABLE"
        reasons.append("no executions logged for this pair")
    elif (cases + enum_size) and (fuzz.get("both_error", 0) + enum_both) / (cases + enum_size) >= VACUOUS_BOTH_ERROR:
        verdict = "UNVERIFIABLE"
        rate = (fuzz.get("both_error", 0) + enum_both) / (cases + enum_size)
        reasons.append(f"{rate:.0%} of executed inputs errored on both sides; agreement is vacuous "
                       "(fix the input schema or adapter)")
    elif cases and not enums and (fuzz.get("outputs") or {}).get("top_share", 0) >= VACUOUS_SAME_OUTPUT:
        verdict = "UNVERIFIABLE"
        o = fuzz["outputs"]
        reasons.append(f"{o['top_share']:.0%} of fuzz cases returned the same output ({o.get('top_output', '?')}); "
                       "the code paths that matter were barely exercised (widen the input schema or generator)")
    else:
        verdict = "NO DIVERGENCE FOUND"
    o = fuzz.get("outputs") or {}
    if cases and WARN_SAME_OUTPUT <= o.get("top_share", 0) < VACUOUS_SAME_OUTPUT:
        warnings.append(f"{o['top_share']:.0%} of fuzz cases returned the same output ({o.get('top_output', '?')}); "
                        "evidence is thinner than the count suggests")
    if cases and WARN_BOTH_ERROR <= both_err_rate < VACUOUS_BOTH_ERROR:
        warnings.append(f"{both_err_rate:.0%} of fuzz cases errored on both sides; evidence is thinner than the count suggests")
    if fuzz.get("timeouts"):
        warnings.append(f"{fuzz['timeouts']} fuzz cases hit the per-case timeout on at least one side")
    if untriaged and verdict == "DIVERGENCE":
        warnings.append(f"{len(untriaged)} further divergence signature(s) not yet triaged (run `isomorph triage`)")
    hangs = [f for f in unver if f.get("diff_class") in ("timeout", "crash")]
    if hangs and verdict == "NO DIVERGENCE FOUND":
        warnings.append(f"{len(hangs)} input class(es) made one side hang or crash; those inputs are UNVERIFIABLE, "
                        "not covered by this verdict (see Unverifiable signals)")
    if not probe:
        warnings.append("self-consistency probe not run; nondeterminism is unchecked")
    return {"pair": name, "verdict": verdict, "reasons": reasons, "warnings": warnings, "summary": summary,
            "findings": findings, "confirmed": confirmed, "unverifiable": unver, "probe": probe,
            "attacks": attacks, "enumerations": enums, "both_error_rate": round(both_err_rate, 4)}


# ------------------------------------------------------------------ ledger

def ledger(pv: dict, d: str) -> dict:
    """Which origins found which signatures (set-based, order-independent)."""
    by_origin: dict[str, dict] = {}
    for rec in read_cases(d):
        o = rec["origin"]
        fam = "attack" if o.startswith("attack:") else o.split(":")[0]
        e = by_origin.setdefault(fam, {"cases": 0, "sigs": set()})
        e["cases"] += 1
        if rec.get("sig"):
            e["sigs"].add(rec["sig"])
    confirmed = {f["sig"] for f in pv["confirmed"]}
    out = {}
    for fam, e in sorted(by_origin.items()):
        sigs = e["sigs"] & confirmed
        others = set().union(*(x["sigs"] for f2, x in by_origin.items() if f2 != fam)) if len(by_origin) > 1 else set()
        out[fam] = {"cases": e["cases"], "confirmed_sigs_hit": len(sigs), "only_this_origin": len(sigs - others)}
    att = pv["attacks"]
    splits = [a for a in att if a["outcome"].startswith("split")]
    rr = [a for a in splits if a.get("right_reason") is not None]
    return {"by_origin": out, "attacks": len(att), "attack_splits": len(splits),
            "attack_hit_rate": round(len(splits) / len(att), 3) if att else None,
            "right_reason": f"{sum(1 for a in rr if a['right_reason'])}/{len(rr)}" if rr else None}


# ------------------------------------------------------------------ annotations

def check_annotations(ann: dict, out: str) -> list[str]:
    """Verify every cited file:line exists in the pinned target roots."""
    problems = []
    for pair, entry in (ann.get("pairs") or {}).items():
        spec = load_json(os.path.join(out, "runs", pair, "spec.json"))
        if not spec:
            problems.append(f"annotations for unknown pair {pair!r}")
            continue
        for sig, a in (entry.get("findings") or {}).items():
            rc = a.get("root_cause") or {}
            for side in ("a", "b"):
                cite = rc.get(side)
                if not cite:
                    continue
                m = re.fullmatch(r"(.+?):(\d+)(?:-(\d+))?", cite)
                if not m:
                    problems.append(f"{pair}/{sig}: root_cause.{side} {cite!r} is not file:line")
                    continue
                root = spec[side].get("root", ".")
                path = next((c for c in (os.path.join(root, m.group(1)), m.group(1)) if os.path.isfile(c)), None)
                if path is None:
                    problems.append(f"{pair}/{sig}: cited file {m.group(1)} not found under side {side.upper()}")
                    continue
                with open(path, encoding="utf-8", errors="replace") as f:
                    n = sum(1 for _ in f)
                if int(m.group(2)) > n:
                    problems.append(f"{pair}/{sig}: {cite} is past end of file ({n} lines)")
    return problems


# ------------------------------------------------------------------ render

def build(out: str, annotations_path: str | None = None) -> dict:
    meta = load_json(os.path.join(out, "meta.json"), {}) or {}
    ann = load_json(annotations_path, {}) if annotations_path else (load_json(os.path.join(out, "annotations.json"), {}) or {})
    ann_problems = check_annotations(ann, out) if ann else []
    pairs = []
    for d in pair_dirs(out):
        pv = pair_verdict(d)
        pv["ledger"] = ledger(pv, d)
        pv["manifest"] = load_json(os.path.join(d, "manifest.json"), {})
        pv["spec"] = load_json(os.path.join(d, "spec.json"), {})
        pv["annotations"] = ((ann.get("pairs") or {}).get(pv["pair"]) or {})
        pairs.append(pv)
    report = {
        "schema": "isomorph-report/1",
        "generated": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "meta": meta,
        "pairs": [_pair_json(p) for p in pairs],
        "contract_findings": ann.get("contract_findings", []),
        "unverifiable_boundary": ann.get("unverifiable_boundary", []),
        "annotation_problems": ann_problems,
        "trust_rule": TRUST_RULE,
    }
    save_json(os.path.join(out, "report.json"), report)
    with open(os.path.join(out, "REPORT.md"), "w", encoding="utf-8") as f:
        f.write(render_md(report, pairs))
    return report


def _pair_json(p: dict) -> dict:
    s = p["summary"]
    return {
        "pair": p["pair"], "verdict": p["verdict"], "reasons": p["reasons"], "warnings": p["warnings"],
        "predicate": s.get("predicate"), "manifest": p["manifest"],
        "fuzz": s.get("fuzz"), "both_error_rate": p["both_error_rate"],
        "probe": {"self_consistent": (p["probe"] or {}).get("self_consistent"), "inputs": (p["probe"] or {}).get("inputs")},
        "enumerations": {k: {kk: v.get(kk) for kk in ("status", "size", "equal", "diverged", "nonterminal", "reason", "inputs_sha256")}
                         for k, v in p["enumerations"].items()},
        "divergences": [_finding_json(f, p["annotations"]) for f in p["confirmed"]],
        "unverifiable_findings": [{"sig": f["sig"], "diff_class": f["diff_class"], "reason": f.get("reason")}
                                  for f in p["unverifiable"]],
        "attacks": [{k: a.get(k) for k in ("id", "hypothesis", "outcome", "sig", "diff_class", "right_reason")}
                    for a in p["attacks"]],
        "ledger": p["ledger"], "ulp": s.get("ulp"),
    }


def _finding_json(f: dict, ann: dict) -> dict:
    a = (ann.get("findings") or {}).get(f["sig"], {})
    return {"sig": f["sig"], "diff_class": f["diff_class"], "path": f["shrunk"]["path"] if f.get("shrunk") else f["path"],
            "count": f["count"], "origins": f["origins"], "repro": f.get("repro"), "recheck": f.get("recheck"),
            "input": f["shrunk"]["input"] if f.get("shrunk") else f["example"]["input"],
            "a": f["shrunk"]["a"] if f.get("shrunk") else f["example"]["a"],
            "b": f["shrunk"]["b"] if f.get("shrunk") else f["example"]["b"],
            "boundaries": f.get("boundaries", []), "features": f.get("features", []),
            "model_asserted": a or None}


def _outcome_text(o: dict) -> str:
    d = dec_outcome(o)
    if d["status"] == "ok":
        return codec.pretty(d["value"], 200)
    if d["status"] == "err":
        return f"throws {d['error'].get('type')}: {d['error'].get('message', '')[:120]}"
    return d["status"]


def _ulp_tol(pred_cfg: dict) -> str | None:
    f = (pred_cfg or {}).get("float", "exact")
    if f == "exact":
        return None
    parts = []
    if f.get("ulp"):
        parts.append(f"{f['ulp']} ULP")
    if f.get("rel"):
        parts.append(f"rel {f['rel']:g} ≈ {f['rel'] / 2.220446049250313e-16:.3g} ULP")
    if f.get("abs"):
        parts.append(f"abs {f['abs']:g}")
    return " or ".join(parts)


def render_md(report: dict, pairs: list[dict]) -> str:
    L = []
    meta = report["meta"]
    L.append("# Isomorph report\n")
    L.append(f"Generated {report['generated']} by the Isomorph engine from logged executions in this folder.\n")
    if meta:
        L.append("## Run\n")
        for side in ("a", "b"):
            m = meta.get(side) or {}
            if m:
                L.append(f"- **{side.upper()}:** `{m.get('path')}` @ `{(m.get('head') or 'no git')[:12]}`"
                         f"{'' if m.get('clean', True) else ' (DIRTY)'}")
        rt = meta.get("runtimes") or {}
        if rt:
            L.append(f"- **Runtimes:** {', '.join(f'{k} {v}' for k, v in rt.items())}")
        L.append(f"- **Seed:** `{meta.get('seed')}`  **Sandbox network:** {meta.get('network', 'unknown')}")
        L.append("")

    L.append("## Verdicts\n")
    for p in pairs:
        n_div = len(p["confirmed"])
        extra = f" — {n_div} root cause{'s' if n_div != 1 else ''}" if n_div else ""
        L.append(f"- **{p['pair']}** · `{p['verdict']}`{extra}")
    L.append("")

    if report["contract_findings"]:
        L.append("## Pre-execution findings (model-asserted)\n")
        for c in report["contract_findings"]:
            L.append(f"- {c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)}")
        L.append("")

    for p in pairs:
        pj = next(x for x in report["pairs"] if x["pair"] == p["pair"])
        L.append(f"## {p['pair']} · {p['verdict']}\n")
        spec = p["spec"]
        if spec:
            a, b = spec.get("a", {}), spec.get("b", {})
            L.append(f"`{a.get('module')}::{a.get('export')}` vs `{b.get('module')}::{b.get('export')}`  ")
        L.append(f"Equality: {pj['predicate'] or 'n/a'}\n")
        for r in p["reasons"]:
            L.append(f"> **UNVERIFIABLE:** {r}\n")
        for w in p["warnings"]:
            L.append(f"> Warning: {w}\n")

        for i, f in enumerate(pj["divergences"], 1):
            L.append(f"### Divergence {i}: `{f['diff_class']}` at `{f['path']}` (sig `{f['sig']}`)\n")
            L.append(f"- **Input:** `{codec.pretty(codec.decode(f['input']), 300)}`")
            L.append(f"- **A:** `{_outcome_text(f['a'])}`")
            L.append(f"- **B:** `{_outcome_text(f['b'])}`")
            rc = f["recheck"] or {}
            L.append(f"- **Reproduced:** {rc.get('matched')}/{rc.get('runs')} fresh-worker reruns. "
                     f"Repro: `{f['repro']}`")
            L.append(f"- **Hit by:** {', '.join(f'{k} ×{v}' for k, v in f['origins'].items())} "
                     f"({f['count']} cases in this cluster)")
            insensitive = []
            for bnd in f["boundaries"]:
                walked = [bnd.get(d) for d in ("down", "up") if bnd.get(d)]
                if walked and all(r.get("first_agree") is None for r in walked):
                    insensitive.append(f"`{bnd['path']}`")  # split held across the whole probed range
                    continue
                for dir_ in ("down", "up"):
                    r = bnd.get(dir_)
                    if not r:
                        continue
                    if r.get("first_agree") is None:
                        L.append(f"- **Observed boundary** `{bnd['path']}` ({dir_}): still splits at "
                                 f"{r.get('split_through')!r}; {r.get('note')}")
                    else:
                        mono = "" if r.get("monotone_sample", True) else " (non-monotone: interior samples agree)"
                        adj = "adjacent values" if r.get("adjacent") else "bisection budget hit"
                        L.append(f"- **Observed boundary** `{bnd['path']}` ({dir_}): splits at "
                                 f"{r['last_split']!r}, agrees at {r['first_agree']!r} ({adj}){mono}")
            if insensitive:
                L.append(f"- **Not sensitive to:** {', '.join(insensitive)} (the split held across the whole "
                         "probed range of each; no boundary there)")
            if f["features"]:
                feats = "; ".join(f"{x['feature']} {x['divergent']} divergent vs {x['agreeing']} agreeing"
                                  for x in f["features"][:5])
                L.append(f"- **Region features:** {feats}")
            ma = f["model_asserted"]
            if ma:
                rc2 = ma.get("root_cause") or {}
                L.append(f"- **Root cause (model-asserted):** A `{rc2.get('a', '?')}` vs B `{rc2.get('b', '?')}` — "
                         f"{rc2.get('mechanism', '')}")
                if ma.get("severity"):
                    L.append(f"- **Severity (model-asserted):** {ma['severity']}")
                if ma.get("blast_radius"):
                    L.append(f"- **Blast radius (model-asserted):** {ma['blast_radius']}")
            L.append("")

        if True:  # evidence block for every verdict
            ev = []
            for name, e in p["enumerations"].items():
                if e.get("status") == "proven":
                    ev.append(f"- **Proven** over domain `{name}`: all {e['size']:,} inputs agree under the "
                              f"predicate (exhaustive; inputs sha256 `{e['inputs_sha256'][:12]}`)")
                elif e.get("status") == "refused":
                    ev.append(f"- Domain `{name}`: enumeration refused — {e.get('reason')}")
                elif e.get("status") == "vacuous":
                    ev.append(f"- Domain `{name}`: **not proven** — {e.get('both_error', 0)} of {e.get('size')} inputs "
                              "errored on both sides, so agreement there says nothing")
                elif e.get("status") == "incomplete":
                    ev.append(f"- Domain `{name}`: **not proven** — {e.get('nonterminal', 0)} of {e.get('size')} inputs "
                              f"hung or crashed on a side; {e.get('equal', 0)} agree, {e.get('diverged', 0)} diverge")
                else:
                    ev.append(f"- Domain `{name}`: {e.get('diverged', 0)} of {e.get('size')} inputs diverge")
            fz = pj["fuzz"]
            if fz and fz.get("cases"):
                bo = fz.get("by_origin", {})
                uniq = fz.get("unique")
                ev.append(f"- **Searched:** {fz['cases']:,} cases ({', '.join(f'{k} {v:,}' for k, v in bo.items())})"
                          + (f", {uniq:,} distinct inputs" if uniq is not None else "")
                          + f"; {fz.get('both_error', 0):,} errored on both sides")
                oc = fz.get("outputs")
                if oc and oc.get("distinct"):
                    ev.append(f"- **Output diversity:** {oc['distinct']:,}{'+' if oc.get('distinct_capped') else ''} distinct "
                              f"outputs on side A; most common ({oc.get('top_output', '?')}) on {oc['top_share']:.0%} of cases")
            att = p["attacks"]
            if att:
                tally: dict = {}
                for a in att:
                    base = a["outcome"].split("+")[0]
                    tally[base] = tally.get(base, 0) + 1
                ood = sum(1 for a in att if "out_of_domain" in a["outcome"])
                parts = ", ".join(f"{v} {k.replace('_', '-')}" for k, v in sorted(tally.items()))
                ev.append(f"- **Reasoned attacks:** {len(att)} run: {parts}" + (f" ({ood} outside the input schema)" if ood else ""))
            ulp = pj.get("ulp") or {}
            tol = _ulp_tol(spec.get("predicate"))
            if ulp.get("compared_floats"):
                hist = " ".join(f"{('0' if k == '0' else f'≤2^{k}')}:{v}" for k, v in ulp.get("ulp_hist_log2", {}).items())
                line = (f"- **Float agreement:** {ulp['compared_floats']:,} float leaves compared; "
                        f"{ulp['exact_mismatch']:,} differed bitwise but passed tolerance; max {ulp['max_ulp']} ULP")
                ev.append(line)
                if hist:
                    ev.append(f"  - ULP histogram: {hist}")
                if tol:
                    ev.append(f"  - Declared tolerance: {tol}. Observed max is {ulp['max_ulp']} ULP; "
                              "anything between the two is slack a real bug could hide in.")
            if ev:
                L.append("**Evidence**\n")
                L.extend(ev)
                L.append("")
        if pj["unverifiable_findings"]:
            L.append("**Unverifiable signals**\n")
            for u in pj["unverifiable_findings"]:
                L.append(f"- `{u['sig']}` {u['diff_class']}: {u['reason']}")
            L.append("")
        if p["attacks"]:
            L.append("**Attack log**\n")
            L.append("| id | outcome | right reason | hypothesis |")
            L.append("|---|---|---|---|")
            for a in p["attacks"]:
                rr = {True: "yes", False: "no", None: "–"}[a.get("right_reason")]
                hyp = (a.get("hypothesis") or "").replace("|", "\\|").replace("\n", " ")[:140]
                L.append(f"| {a['id']} | {a['outcome']} | {rr} | {hyp} |")
            L.append("")
        lg = pj["ledger"]
        if lg["by_origin"]:
            parts = [f"{k}: {v['cases']:,} cases, {v['confirmed_sigs_hit']} root cause{'s' * (v['confirmed_sigs_hit'] != 1)} hit "
                     f"({v['only_this_origin']} only by {k})" for k, v in lg["by_origin"].items()]
            L.append("**Ledger:** " + "; ".join(parts) + "\n")

    if report["unverifiable_boundary"]:
        L.append("## The UNVERIFIABLE boundary\n")
        for u in report["unverifiable_boundary"]:
            L.append(f"- {u if isinstance(u, str) else json.dumps(u, ensure_ascii=False)}")
        L.append("")
    if report["annotation_problems"]:
        L.append("## Annotation problems\n")
        L.append("Model-asserted citations that did not check out:\n")
        for x in report["annotation_problems"]:
            L.append(f"- {x}")
        L.append("")
    L.append("---\n")
    L.append(f"*{TRUST_RULE}*\n")
    return "\n".join(L)


# ------------------------------------------------------------------ audit

def audit(out: str, replay: bool = True) -> dict:
    """Recompute every report claim from the raw logs; replay every repro."""
    from .pipeline import replay_repro

    checks = []

    def check(ok: bool, what: str) -> None:
        checks.append({"ok": bool(ok), "check": what})

    report = load_json(os.path.join(out, "report.json"))
    check(report is not None, "report.json exists")
    for d in pair_dirs(out):
        name = os.path.basename(d)
        pv = pair_verdict(d)
        rj = next((p for p in (report or {}).get("pairs", []) if p["pair"] == name), None)
        check(rj is not None, f"{name}: present in report.json")
        if rj:
            check(rj["verdict"] == pv["verdict"], f"{name}: verdict {rj['verdict']} matches recomputation ({pv['verdict']})")
        # recount from cases.jsonl
        counts: dict[str, int] = {}
        origins: dict[str, int] = {}
        for rec in read_cases(d):
            fam = "attack" if rec["origin"].startswith("attack:") else rec["origin"].split(":")[0]
            origins[fam] = origins.get(fam, 0) + 1
            if rec.get("sig"):
                counts[rec["sig"]] = counts.get(rec["sig"], 0) + 1
        fz = pv["summary"].get("fuzz") or {}
        fuzz_logged = sum(v for k, v in origins.items() if k in ("edge", "random", "mutation"))
        check(fuzz_logged == fz.get("cases", 0), f"{name}: fuzz case count {fz.get('cases', 0)} == logged {fuzz_logged}")
        for sig, f in pv["findings"].items():
            check(counts.get(sig, 0) == f["count"], f"{name}/{sig}: cluster count {f['count']} == logged {counts.get(sig, 0)}")
        orphans = sorted(set(counts) - set(pv["findings"]))
        check(not orphans, f"{name}: every logged split belongs to a finding" + (f" (orphans: {orphans[:3]})" if orphans else ""))
        if pv["verdict"] == "NO DIVERGENCE FOUND":
            open_ = [s for s, f in pv["findings"].items() if f.get("status") != "unverifiable"]
            check(not open_, f"{name}: NO DIVERGENCE FOUND has no unresolved split signatures" + (f" ({open_[:3]})" if open_ else ""))
        for dom, e in pv["enumerations"].items():
            if e.get("status") in ("proven", "diverged", "incomplete", "vacuous"):
                import hashlib

                h = hashlib.sha256()
                n = 0
                for v in schema.enumerate_all(e["schema"]):
                    h.update(codec.canonical_key(codec.encode(v)).encode())
                    n += 1
                check(h.hexdigest() == e["inputs_sha256"] and n == e["size"],
                      f"{name}: enumeration {dom} covers exactly {e['size']} inputs (digest recomputed)")
                logged = origins.get("enum", 0)
                check(logged >= e["size"], f"{name}: enumeration {dom} executions logged ({logged} enum cases)")
        if replay:
            for f in pv["confirmed"]:
                if f.get("repro"):
                    r = replay_repro(os.path.join(out, f["repro"]), out)
                    check(r["reproduced"], f"{name}/{f['sig']}: repro {f['repro']} reproduces in fresh workers")
    ok = all(c["ok"] for c in checks)
    res = {"ok": ok, "checks": checks}
    save_json(os.path.join(out, "audit.json"), res)
    return res
