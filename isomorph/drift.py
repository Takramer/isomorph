"""isomorph baseline / drift: a regression alarm over graded evidence.

    isomorph baseline [--out REPORTDIR] --write FILE
    isomorph drift --baseline FILE [--out REPORTDIR] [--replay] [--json]

`baseline` snapshots, per pair: the verdict, the sorted confirmed divergence
signatures, the proven (exhaustively enumerated) domains, the evidence budget
that survived (fuzz cases, attacks that held) and a corpus of full inputs
(every confirmed shrunk input plus every attack input from cases.jsonl).
The file is deterministic: sorted keys, no timestamps.

`drift` compares a (re)run report directory against a baseline:

  NEW signature         a confirmed divergence the baseline did not have   exit 1
  evidence regression   verdict worsened, a proven domain is no longer     exit 2
                        proven, a pair is newly UNVERIFIABLE or missing,
                        or the fuzz case budget shrank
  NOT REPRODUCED        a baseline signature absent from the current       exit 0
                        report. Never reported as "fixed": a smaller or
                        different budget can simply miss it.

With --replay the baseline corpus is first re-executed in fresh workers
against the current targets (isomorph.engine.Pair, spec from
runs/<pair>/spec.json), so an old signature that still reproduces is not
called vanished merely because the current fuzz run did not happen to find it,
and a corpus input that now diverges with an unseen signature counts as NEW.

Exit codes: 0 nothing actionable, 1 new signatures (wins when both 1 and 2
apply; both are always printed), 2 evidence regressions, 3 engine error.
"""

from __future__ import annotations

import json
import os
import sys

from . import __version__, codec
from . import spec as specmod
from .engine import load_json

SCHEMA = "isomorph-baseline/1"
VERDICT_NDF = "NO DIVERGENCE FOUND"
VERDICT_DIV = "DIVERGENCE"
VERDICT_UNV = "UNVERIFIABLE"


def _p(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


class DriftError(Exception):
    """Engine-level failure (exit 3)."""


# ------------------------------------------------------------------ snapshot

def _pair_state(d: str) -> dict:
    """Current evidence for one run dir, computed by the report module so
    verdicts here always agree with REPORT.md."""
    from .report import pair_verdict, read_cases

    pv = pair_verdict(d)
    fuzz = (pv.get("summary") or {}).get("fuzz") or {}
    attacks = pv.get("attacks") or []
    corpus: dict[str, object] = {}
    for f in pv["confirmed"]:
        sh = f.get("shrunk") or f.get("example") or {}
        if "input" in sh:
            corpus[codec.canonical_key(sh["input"])] = sh["input"]
    for rec in read_cases(d):
        if str(rec.get("origin", "")).startswith("attack:") and "input" in rec:
            corpus[codec.canonical_key(rec["input"])] = rec["input"]
    return {
        "verdict": pv["verdict"],
        "sigs": sorted({f["sig"] for f in pv["confirmed"]}),
        "proven": sorted(k for k, e in pv["enumerations"].items() if e.get("status") == "proven"),
        "enum_status": {k: e.get("status") for k, e in sorted(pv["enumerations"].items())},
        "survived": {"cases": int(fuzz.get("cases", 0) or 0),
                     "attacks": sum(1 for a in attacks if str(a.get("outcome", "")).startswith("held"))},
        "corpus": [corpus[k] for k in sorted(corpus)],
        "info": {f["sig"]: {"diff_class": f.get("diff_class"), "path": (f.get("shrunk") or {}).get("path", f.get("path")),
                            "repro": f.get("repro")} for f in pv["confirmed"]},
    }


def snapshot(out: str) -> dict:
    """Baseline document for a report directory."""
    from .report import pair_dirs

    dirs = pair_dirs(out)
    if not dirs:
        raise DriftError("no runs/<pair> directories under %s (run `isomorph run` first)" % out)
    meta = load_json(os.path.join(out, "meta.json"), {}) or {}
    pairs = {}
    seed = meta.get("seed")
    engine_sha = None
    for d in dirs:
        name = os.path.basename(d)
        st = _pair_state(d)
        pairs[name] = {k: st[k] for k in ("verdict", "sigs", "proven", "survived", "corpus")}
        man = load_json(os.path.join(d, "manifest.json"), {}) or {}
        if seed is None:
            seed = man.get("seed")
        engine_sha = engine_sha or man.get("engine_sha")
    commits = {}
    for w in ("a", "b"):
        head = (meta.get(w) or {}).get("head")
        if head:
            commits[w] = head
    return {"schema": SCHEMA, "seed": seed, "engine": {"version": __version__, "sha": engine_sha},
            "commits": commits, "pairs": pairs}


def write_baseline(out: str, path: str) -> dict:
    doc = snapshot(out)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1, sort_keys=True, ensure_ascii=True, allow_nan=False)
        f.write("\n")
    os.replace(tmp, path)
    return doc


# ------------------------------------------------------------------ replay

def replay_corpus(out: str, name: str, corpus: list, baseline_sigs: set, seed) -> dict:
    """Re-execute baseline corpus inputs against the current targets in fresh workers."""
    from .engine import Pair
    from .pipeline import guard_paths

    spec_path = os.path.join(out, "runs", name, "spec.json")
    if not os.path.exists(spec_path):
        raise DriftError("%s: %s is missing; cannot replay" % (name, spec_path))
    try:
        spec = specmod.load(spec_path)
        guard_paths(spec)
        pair = Pair(spec, out, str(seed) if seed is not None else None)
    except (specmod.SpecError, OSError) as e:
        raise DriftError("%s: cannot open pair for replay: %s" % (name, e))
    reproduced: set = set()
    other: dict = {}
    errors = 0
    try:
        for enc in corpus:
            try:
                value = codec.decode(enc)
                oa, ob, v = pair.run(value, use_cache=False)
            except Exception:  # noqa: BLE001 - an input the current spec cannot even build is counted, not hidden
                errors += 1
                continue
            if v.equal or v.diff_class in ("timeout", "crash"):
                continue
            sig = v.signature(pair.name)
            if sig in reproduced or sig in other:
                continue
            rc = pair.recheck(value, sig, False)  # same confirmation rule as triage
            if rc.get("status") != "confirmed":
                continue
            if sig in baseline_sigs:
                reproduced.add(sig)
            else:
                other[sig] = {"diff_class": v.diff_class, "path": v.path, "input": enc}
    finally:
        pair.close()
    return {"inputs": len(corpus), "errors": errors, "reproduced": sorted(reproduced),
            "unseen": {k: other[k] for k in sorted(other)}}


# ------------------------------------------------------------------ comparison

def compare(base: dict, cur: dict[str, dict], replay: dict[str, dict] | None = None) -> dict:
    """Pure function: baseline doc + current per-pair state (+ replay results) -> drift report."""
    new, regress, vanished, notes = [], [], [], []
    per_pair = {}
    for name in sorted(set(base["pairs"]) | set(cur)):
        b = base["pairs"].get(name)
        c = cur.get(name)
        rp = (replay or {}).get(name)
        entry = {"baseline_verdict": b["verdict"] if b else None, "current_verdict": c["verdict"] if c else None}
        per_pair[name] = entry
        if b is None:
            notes.append({"pair": name, "note": "pair not in baseline (new pair)"})
            for sig in c["sigs"]:
                new.append({"pair": name, "sig": sig, **(c["info"].get(sig) or {})})
            continue
        if c is None:
            regress.append({"pair": name, "kind": "pair_missing",
                            "detail": "pair is in the baseline but has no run in the current report"})
            continue
        bsigs, csigs = set(b["sigs"]), set(c["sigs"])
        entry["cases"] = {"baseline": b["survived"]["cases"], "current": c["survived"]["cases"]}
        for sig in sorted(csigs - bsigs):
            new.append({"pair": name, "sig": sig, **(c["info"].get(sig) or {})})
        if rp:
            for sig, info in sorted(rp["unseen"].items()):
                if sig not in csigs:
                    new.append({"pair": name, "sig": sig, "diff_class": info["diff_class"], "path": info["path"],
                                "source": "replay of a baseline corpus input"})
        replayed = set(rp["reproduced"]) if rp else set()
        for sig in sorted(bsigs - csigs):
            if sig in replayed:
                notes.append({"pair": name, "sig": sig,
                              "note": "STILL REPRODUCES on replay of the baseline corpus, but the current run did not find it"})
            else:
                vanished.append({"pair": name, "sig": sig})
        bv, cv = b["verdict"], c["verdict"]
        if cv == VERDICT_UNV and bv != VERDICT_UNV:
            regress.append({"pair": name, "kind": "newly_unverifiable",
                            "detail": "verdict %s -> %s: current evidence cannot support a verdict" % (bv, cv)})
        elif bv == VERDICT_NDF and cv == VERDICT_DIV:
            regress.append({"pair": name, "kind": "verdict_worsened", "detail": "verdict %s -> %s" % (bv, cv)})
        for dom in sorted(set(b["proven"]) - set(c["proven"])):
            regress.append({"pair": name, "kind": "proof_lost", "domain": dom,
                            "detail": "domain %r was proven in the baseline; now %s" % (
                                dom, c["enum_status"].get(dom, "not enumerated"))})
        if c["survived"]["cases"] < b["survived"]["cases"]:
            regress.append({"pair": name, "kind": "smaller_budget",
                            "detail": "fuzz cases %d -> %d" % (b["survived"]["cases"], c["survived"]["cases"])})
        if c["survived"]["attacks"] < b["survived"]["attacks"]:
            notes.append({"pair": name, "note": "attacks that held: %d -> %d (informational)" % (
                b["survived"]["attacks"], c["survived"]["attacks"])})
    rc = 1 if new else (2 if regress else 0)
    return {"schema": "isomorph-drift/1", "exit": rc, "new": new, "regressions": regress,
            "not_reproduced": vanished, "notes": notes, "pairs": per_pair,
            "replay": {k: {kk: v[kk] for kk in ("inputs", "errors", "reproduced")} for k, v in (replay or {}).items()}
            if replay is not None else None}


def render(rep: dict, base_path: str, base: dict, out: str) -> str:
    L = []
    L.append("isomorph drift  baseline=%s (seed %s, engine %s)  report=%s" % (
        base_path, base.get("seed"), (base.get("engine") or {}).get("version"), out))
    L.append("")
    for name, e in rep["pairs"].items():
        bits = "%s -> %s" % (e["baseline_verdict"] or "(none)", e["current_verdict"] or "(none)")
        if e.get("cases"):
            bits += "   fuzz cases %d -> %d" % (e["cases"]["baseline"], e["cases"]["current"])
        L.append("pair %-24s %s" % (name, bits))
    L.append("")
    for n in rep["new"]:
        L.append("NEW SIGNATURE   %s/%s  %s at %s%s%s" % (
            n["pair"], n["sig"], n.get("diff_class") or "?", n.get("path") or "?",
            ("  repro: " + n["repro"]) if n.get("repro") else "",
            ("  [" + n["source"] + "]") if n.get("source") else ""))
    for r in rep["regressions"]:
        L.append("EVIDENCE REGRESSION   %s: %s -- %s" % (r["pair"], r["kind"], r["detail"]))
    for v in rep["not_reproduced"]:
        L.append("NOT REPRODUCED at this budget   %s/%s  (in the baseline, absent now; not evidence of a fix)" % (
            v["pair"], v["sig"]))
    for n in rep["notes"]:
        L.append("note   %s%s: %s" % (n["pair"], ("/" + n["sig"]) if n.get("sig") else "", n["note"]))
    if not (rep["new"] or rep["regressions"] or rep["not_reproduced"] or rep["notes"]):
        L.append("no drift: same signatures, no evidence lost")
    L.append("")
    L.append("summary: %d new signature(s), %d evidence regression(s), %d not reproduced -> exit %d" % (
        len(rep["new"]), len(rep["regressions"]), len(rep["not_reproduced"]), rep["exit"]))
    return "\n".join(L)


# ------------------------------------------------------------------ commands

def cmd_baseline(a) -> int:
    try:
        doc = write_baseline(a.out, a.write)
    except DriftError as e:
        _p("baseline: %s" % e)
        return 3
    n = sum(len(p["sigs"]) for p in doc["pairs"].values())
    _p("baseline: %d pair(s), %d confirmed signature(s), %d corpus input(s) -> %s" % (
        len(doc["pairs"]), n, sum(len(p["corpus"]) for p in doc["pairs"].values()), a.write))
    return 0


def cmd_drift(a) -> int:
    try:
        base = load_json(a.baseline)
        if not isinstance(base, dict) or base.get("schema") != SCHEMA:
            raise DriftError("%s is not an %s file" % (a.baseline, SCHEMA))
        from .report import pair_dirs

        dirs = pair_dirs(a.out)
        if not dirs:
            raise DriftError("no runs/<pair> directories under %s" % a.out)
        cur = {os.path.basename(d): _pair_state(d) for d in dirs}
        replay = None
        if a.replay:
            replay = {}
            for name, b in sorted(base["pairs"].items()):
                if name in cur:
                    replay[name] = replay_corpus(a.out, name, b.get("corpus") or [], set(b["sigs"]), base.get("seed"))
        rep = compare(base, cur, replay)
    except DriftError as e:
        _p("drift: %s" % e)
        return 3
    except (OSError, ValueError, KeyError) as e:
        _p("drift: engine error: %s: %s" % (type(e).__name__, e))
        return 3
    if a.json:
        print(json.dumps(rep, indent=1, sort_keys=True, ensure_ascii=False))
    else:
        print(render(rep, a.baseline, base, a.out))
    return rep["exit"]


def register(sub, common) -> None:
    p = sub.add_parser("baseline", help="snapshot verdicts, signatures, proofs, budget and corpus to a file")
    p.add_argument("--write", required=True, metavar="FILE")
    common(p, seed=False)
    p.set_defaults(fn=cmd_baseline)

    p = sub.add_parser("drift", help="compare a report dir with a baseline (exit 1 new sig, 2 evidence regression)")
    p.add_argument("--baseline", required=True, metavar="FILE")
    p.add_argument("--replay", action="store_true", help="re-execute the baseline corpus in fresh workers first")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    common(p, seed=False)
    p.set_defaults(fn=cmd_drift)
