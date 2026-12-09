"""Seeded-mutation benchmark (Gate 2): `isomorph eval`.

For every pair under eval/pairs/<name>/ (ref.py + port.mjs + spec.json +
mutants/*.json) the engine runs, with no model involvement:

  baseline   the unmutated pair            -> must be clean
  mutant     one exact-string replacement  -> behavioral: must be detected
                                              equivalent: must be clean

Each variant runs in its own scratch copy of the pair directory through
isomorph.pipeline.Session: probe, enumerate every declared domain, fuzz at
the chosen budget, triage (shrink + fresh-worker recheck).

Scoring is mechanical:
  * a behavioral mutant is DETECTED iff some finding is `confirmed` AND its
    shrunk input, replayed in fresh workers against the UNMUTATED pair,
    agrees there (so the split is attributable to the mutation);
  * a baseline or equivalent mutant with any confirmed finding is a FALSE
    POSITIVE;
  * cases-to-first-detection is first_case + 1 (the engine's cases.jsonl
    index, which counts enumeration cases before fuzz cases) of the earliest
    attributable finding.

Same suite + budget + seed -> same results document, except its "timing"
field (wall clock), which is kept separate for that reason.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import sys
import tempfile
import time
from typing import Any

from . import __version__, codec
from . import spec as specmod
from .engine import BUDGETS, Pair

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
DEFAULT_SUITE = os.path.join(REPO, "eval", "pairs")
DEFAULT_RESULTS = os.path.join(REPO, "eval", "results")
DEFAULT_SEED = "isomorph-eval"
GATE2_RECALL = 0.85
KINDS = ("behavioral", "equivalent")


class EvalError(specmod.SpecError):
    """A malformed benchmark (bad mutant, missing file): fix the suite, not the engine."""


# ------------------------------------------------------------------ suite

def discover(suite: str, only: list[str] | None = None) -> list[dict]:
    if not os.path.isdir(suite):
        raise EvalError(f"suite directory {suite} not found")
    names = sorted(n for n in os.listdir(suite) if os.path.isfile(os.path.join(suite, n, "spec.json")))
    if only:
        missing = [n for n in only if n not in names]
        if missing:
            raise EvalError(f"unknown pair(s): {', '.join(missing)} (have: {', '.join(names)})")
        names = [n for n in names if n in only]
    pairs = []
    for n in names:
        d = os.path.join(suite, n)
        mdir = os.path.join(d, "mutants")
        muts = []
        if os.path.isdir(mdir):
            for fn in sorted(os.listdir(mdir)):
                if fn.endswith(".json"):
                    muts.append(load_mutant(os.path.join(mdir, fn)))
        ids = [m["id"] for m in muts]
        if len(set(ids)) != len(ids):
            raise EvalError(f"{n}: duplicate mutant ids")
        pairs.append({"name": n, "dir": d, "mutants": muts})
    return pairs


def load_mutant(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        try:
            m = json.load(f)
        except json.JSONDecodeError as e:
            raise EvalError(f"{path}: invalid JSON: {e}") from None
    errs = []
    if not isinstance(m.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9._-]+", m.get("id") or ""):
        errs.append("id: letters, digits, . _ - only")
    if m.get("side") not in ("a", "b"):
        errs.append("side: 'a' or 'b'")
    if m.get("kind") not in KINDS:
        errs.append("kind: 'behavioral' or 'equivalent'")
    reps = m.get("replace")
    if not isinstance(reps, list) or not reps:
        errs.append("replace: non-empty list of {old, new}")
    else:
        for r in reps:
            if not (isinstance(r, dict) and isinstance(r.get("old"), str) and isinstance(r.get("new"), str)
                    and r["old"] and r["old"] != r["new"]):
                errs.append("replace: each entry needs a non-empty 'old' and a different 'new'")
                break
    if errs:
        raise EvalError(f"{path}: " + "; ".join(errs))
    m["_path"] = path
    return m


def apply_mutant(src_dir: str, spec: dict, m: dict) -> str:
    """Apply m's replacements to its side's module inside src_dir. Each 'old'
    must occur exactly once (in the file as it stands when applied)."""
    side = specmod.side_config(spec, m["side"])
    target = os.path.join(side["root"], side["module"])
    with open(target, encoding="utf-8") as f:
        text = f.read()
    for r in m["replace"]:
        n = text.count(r["old"])
        if n != 1:
            raise EvalError(f"mutant {m['id']}: replacement text found {n} times in {side['module']} (need exactly 1): "
                            f"{r['old'][:60]!r}")
        text = text.replace(r["old"], r["new"])
    with open(target, "w", encoding="utf-8") as f:
        f.write(text)
    return target


# ------------------------------------------------------------------ running

def _copy_pair(pair_dir: str, dest: str) -> str:
    shutil.copytree(pair_dir, dest, ignore=shutil.ignore_patterns("mutants", "__pycache__", "*.pyc"))
    return dest


def run_variant(pair: dict, m: dict | None, work: str, seed: str, budget: str, max_enum: int) -> dict:
    """Run the mechanical pipeline on one variant (baseline if m is None)."""
    from .pipeline import Session
    from .report import pair_verdict

    vid = m["id"] if m else "baseline"
    vdir = os.path.join(work, pair["name"], vid)
    shutil.rmtree(vdir, ignore_errors=True)
    os.makedirs(vdir)
    src = _copy_pair(pair["dir"], os.path.join(vdir, "src"))
    spec_path = os.path.join(src, "spec.json")
    if m:
        apply_mutant(src, specmod.load(spec_path), m)
    out = os.path.join(vdir, "out")
    t0 = time.monotonic()
    s = Session(spec_path, out, seed)
    try:
        probe = s.probe()
        enums = {}
        for d in (s.spec.get("domains") or {}):
            r = s.enumerate(d, max_enum)
            enums[d] = r["status"]
        fz = s.fuzz(budget, None)
        s.triage(map_boundaries=False)
        findings = [dict(it) for _, it in sorted(s.findings.items.items(), key=lambda kv: kv[1]["first_case"])]
        run_dir = s.dir
    finally:
        try:
            s.close()
        except Exception:
            s.pair.close()  # close() persists evidence before stopping workers; never leak them
            raise
    verdict = pair_verdict(run_dir)["verdict"]
    return {"variant": vid, "src": src, "run_dir": run_dir, "findings": findings, "probe_ok": probe["self_consistent"],
            "enumerations": enums, "fuzz_cases": fz["cases"], "engine_verdict": verdict,
            "seconds": round(time.monotonic() - t0, 3)}


class BaselineReplayer:
    """Fresh-worker replays against the unmutated copy of a pair."""

    def __init__(self, src: str, work: str, seed: str):
        spec = specmod.load(os.path.join(src, "spec.json"))
        self.pair = Pair(spec, os.path.join(work, "replay"), seed)

    def agrees(self, encoded_input: Any) -> tuple[bool, str]:
        oa, ob, v = self.pair.fresh_run(codec.decode(encoded_input))
        return v.equal, ("" if v.equal else f"{v.diff_class} at {v.path}: {v.detail}")

    def close(self) -> None:
        self.pair.close()


def score_variant(kind: str, res: dict, replayer: BaselineReplayer | None) -> dict:
    confirmed = [f for f in res["findings"] if f.get("status") == "confirmed"]
    unver = [f for f in res["findings"] if f.get("status") == "unverifiable"]
    fdocs = []
    first = None
    for f in res["findings"]:
        doc = {"sig": f["sig"], "status": f.get("status"), "diff_class": f["diff_class"], "path": f["path"],
               "first_case": f["first_case"], "first_origin": f["first_origin"],
               "shrunk_input": (f.get("shrunk") or {}).get("input")}
        if f.get("status") == "confirmed" and kind == "behavioral" and replayer is not None:
            ok, detail = replayer.agrees(doc["shrunk_input"])
            doc["baseline_replay"] = "agrees" if ok else "diverges"
            if not ok:
                doc["baseline_detail"] = detail
            if ok and (first is None or f["first_case"] < first["first_case"]):
                first = f
        fdocs.append(doc)
    out = {"confirmed": len(confirmed), "unverifiable": len(unver), "findings": fdocs,
           "probe_ok": res["probe_ok"], "enumerations": res["enumerations"], "fuzz_cases": res["fuzz_cases"],
           "engine_verdict": res["engine_verdict"]}
    if kind == "behavioral":
        out["outcome"] = "DETECTED" if first else "MISSED"
        if first:
            out["first_detection"] = {"cases": first["first_case"] + 1, "origin": first["first_origin"],
                                      "diff_class": first["diff_class"], "path": first["path"], "sig": first["sig"]}
        unattributed = [d for d in fdocs if d.get("baseline_replay") == "diverges"]
        if unattributed:
            out["unattributed"] = len(unattributed)
    else:  # baseline / equivalent
        out["outcome"] = "FALSE-POSITIVE" if confirmed else "CLEAN"
    return out


def run_suite(pairs: list[dict], work: str, seed: str, budget: str, max_enum: int,
              only_mutants: list[str] | None = None, log=lambda s: None) -> tuple[dict, dict]:
    rows = []
    timing: dict = {}
    t_all = time.monotonic()
    for p in pairs:
        muts = [m for m in p["mutants"] if not only_mutants or m["id"] in only_mutants]
        base = run_variant(p, None, work, seed, budget, max_enum)
        timing[p["name"] + "/baseline"] = base["seconds"]
        row = {"pair": p["name"], "variant": "baseline", "kind": "baseline", "side": None,
               "description": "unmutated pair", **score_variant("baseline", base, None)}
        rows.append(row)
        log(_fmt_row(row, base["seconds"]))
        replayer = BaselineReplayer(base["src"], os.path.join(work, p["name"]), seed)
        try:
            for m in muts:
                try:
                    res = run_variant(p, m, work, seed, budget, max_enum)
                    sc = score_variant(m["kind"], res, replayer)
                    secs = res["seconds"]
                except EvalError:
                    raise
                except Exception as e:  # noqa: BLE001 - an engine error is a benchmark result, not a crash
                    sc = {"outcome": "ERROR", "error": f"{type(e).__name__}: {e}"}
                    secs = 0.0
                timing[p["name"] + "/" + m["id"]] = secs
                row = {"pair": p["name"], "variant": m["id"], "kind": m["kind"], "side": m["side"],
                       "description": m.get("description", ""), **sc}
                rows.append(row)
                log(_fmt_row(row, secs))
        finally:
            replayer.close()
    totals = _totals(rows)
    timing_doc = {"wall_seconds_total": round(time.monotonic() - t_all, 3), "per_variant_seconds": timing,
                  "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    return {"rows": rows, "totals": totals}, timing_doc


def _totals(rows: list[dict]) -> dict:
    beh = [r for r in rows if r["kind"] == "behavioral"]
    eqv = [r for r in rows if r["kind"] == "equivalent"]
    base = [r for r in rows if r["kind"] == "baseline"]
    det = [r for r in beh if r["outcome"] == "DETECTED"]
    fp = [r for r in eqv + base if r["outcome"] == "FALSE-POSITIVE"]
    errors = [r for r in rows if r["outcome"] == "ERROR"]
    firsts = sorted(r["first_detection"]["cases"] for r in det)
    flagged = len(det) + len(fp)
    return {
        "behavioral": len(beh), "detected": len(det),
        "recall": round(len(det) / len(beh), 4) if beh else None,
        "equivalent": len(eqv), "baselines": len(base),
        "false_positives": len(fp), "false_positive_variants": [r["pair"] + "/" + r["variant"] for r in fp],
        "precision": round(len(det) / flagged, 4) if flagged else None,
        "missed": [r["pair"] + "/" + r["variant"] for r in beh if r["outcome"] == "MISSED"],
        "unattributed_findings": sum(r.get("unattributed", 0) for r in beh),
        "errors": len(errors), "errored": [r["pair"] + "/" + r["variant"] for r in errors],
        "median_cases_to_first_detection": firsts[len(firsts) // 2] if firsts else None,
        "baselines_clean": all(r["outcome"] == "CLEAN" and r.get("engine_verdict") == "NO DIVERGENCE FOUND"
                               for r in base),
    }


# ------------------------------------------------------------------ output

_COLS = ("pair", "variant", "kind", "side", "outcome", "1st@case", "origin", "conf", "unver", "secs")


def _row_cells(r: dict, secs: float | None) -> list[str]:
    fd = r.get("first_detection") or {}
    kind = {"behavioral": "behav", "equivalent": "equiv", "baseline": "base"}.get(r["kind"], r["kind"])
    outcome = r["outcome"]
    if r.get("unattributed"):
        outcome += "*"
    return [r["pair"], r["variant"], kind, r.get("side") or "-", outcome,
            str(fd["cases"]) if fd else "-", fd.get("origin", "-") if fd else "-",
            str(r.get("confirmed", "-")), str(r.get("unverifiable", "-")),
            "%.1f" % secs if secs is not None else "-"]


_WIDTHS = (10, 28, 5, 4, 14, 8, 16, 4, 5, 5)


def _fmt_cells(cells: list[str]) -> str:
    return "  ".join(c.ljust(w) if i < len(cells) - 1 else c.rjust(w)
                     for i, (c, w) in enumerate(zip(cells, _WIDTHS)))


def _fmt_row(r: dict, secs: float | None) -> str:
    return _fmt_cells(_row_cells(r, secs))


def format_table(doc: dict, timing: dict) -> str:
    lines = [_fmt_cells(list(_COLS)), _fmt_cells(["-" * w for w in _WIDTHS])]
    per = timing.get("per_variant_seconds", {})
    for r in doc["rows"]:
        lines.append(_fmt_row(r, per.get(r["pair"] + "/" + r["variant"])))
    t = doc["totals"]
    lines.append("")
    rec = "n/a" if t["recall"] is None else "%.1f%%" % (100 * t["recall"])
    lines.append("recall          %d/%d behavioral mutants detected = %s   (Gate 2 target >= %d%%)"
                 % (t["detected"], t["behavioral"], rec, int(GATE2_RECALL * 100)))
    prec = "n/a" if t["precision"] is None else "%.1f%%" % (100 * t["precision"])
    lines.append("false positives %d across %d equivalent mutants + %d baselines   (precision %s)"
                 % (t["false_positives"], t["equivalent"], t["baselines"], prec))
    if t["false_positive_variants"]:
        lines.append("                " + ", ".join(t["false_positive_variants"]))
    if t["missed"]:
        lines.append("missed          " + ", ".join(t["missed"]))
    if t["unattributed_findings"]:
        lines.append("* %d confirmed finding(s) on mutants also diverge on the unmutated pair (not counted)"
                     % t["unattributed_findings"])
    if t["errors"]:
        lines.append("errors          %d variant(s) crashed the engine, counted as not detected: %s"
                     % (t["errors"], ", ".join(t["errored"])))
    if t["median_cases_to_first_detection"] is not None:
        lines.append("median cases to first detection: %d" % t["median_cases_to_first_detection"])
    lines.append("baselines clean: %s   wall time: %.1fs" % ("yes" if t["baselines_clean"] else "NO",
                                                           timing.get("wall_seconds_total", 0.0)))
    return "\n".join(lines)


def _results_name(budget: str, seed: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", seed)
    return "%s-seed-%s.json" % (budget, safe)


def _engine_sha() -> str:
    """Same hash as spec.manifest()'s engine_sha: every .py/.mjs in the package."""
    import hashlib

    h = hashlib.sha256()
    for root, _, files in sorted(os.walk(HERE)):
        for fn in sorted(files):
            if fn.endswith((".py", ".mjs")):
                with open(os.path.join(root, fn), "rb") as f:
                    h.update(fn.encode() + f.read())
    return h.hexdigest()[:16]


def build_doc(core: dict, timing: dict, budget: str, seed: str, suite: str, pairs: list[dict]) -> dict:
    return {
        "benchmark": "isomorph seeded-mutation suite (Gate 2)",
        "engine_version": __version__, "engine_sha": _engine_sha(),
        "budget": budget, "cases_per_fuzz": BUDGETS[budget], "seed": seed,
        "pairs": [p["name"] for p in pairs],
        "totals": core["totals"], "results": core["rows"],
        "timing": timing,  # the only nondeterministic field
    }


# ------------------------------------------------------------------ command

def cmd_eval(a) -> int:
    quiet = getattr(a, "quiet", False)
    log = (lambda s: None) if quiet else (lambda s: print(s, file=sys.stderr, flush=True))
    suite = os.path.abspath(a.suite)
    only = [x.strip() for x in a.pairs.split(",") if x.strip()] if a.pairs else None
    only_m = [x.strip() for x in a.mutants.split(",") if x.strip()] if a.mutants else None
    pairs = discover(suite, only)
    if not pairs:
        raise EvalError(f"no pairs under {suite}")
    seed = a.seed or DEFAULT_SEED
    tmp = None
    if a.out:
        work = os.path.abspath(a.out)
        os.makedirs(work, exist_ok=True)
    else:
        tmp = work = tempfile.mkdtemp(prefix="isomorph-eval-")
    try:
        log("isomorph eval: %d pairs, budget %s (%d fuzz cases), seed %r, work %s"
            % (len(pairs), a.budget, BUDGETS[a.budget], seed, work))
        log(_fmt_cells(list(_COLS)))
        core, timing = run_suite(pairs, work, seed, a.budget, a.max_enum, only_m, log)
    finally:
        if tmp and not a.keep:
            shutil.rmtree(tmp, ignore_errors=True)
    doc = build_doc(core, timing, a.budget, seed, suite, pairs)
    if a.json:
        print(json.dumps(doc, indent=1, ensure_ascii=True))
    else:
        print(format_table(core, timing))
    if a.save is not None:
        path = a.save or os.path.join(DEFAULT_RESULTS, _results_name(a.budget, seed))
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=1, ensure_ascii=True, allow_nan=False)
            f.write("\n")
        log("wrote " + path)
    t = core["totals"]
    rc = 0
    if t["errors"]:
        rc = 3
    elif t["recall"] is not None and t["recall"] < a.min_recall:
        log("FAIL: recall %.3f < --min-recall %.3f" % (t["recall"], a.min_recall))
        rc = 1
    elif a.strict and (t["false_positives"] or not t["baselines_clean"]):
        log("FAIL: --strict and %d false positive(s) / unclean baseline" % t["false_positives"])
        rc = 1
    return rc


def register(sub, common) -> None:
    p = sub.add_parser("eval", help="seeded-mutation benchmark (Gate 2): recall and false positives, no model")
    p.add_argument("--pairs", default=None, help="comma-separated pair names (default: all under --suite)")
    p.add_argument("--mutants", default=None, help="comma-separated mutant ids to run (baselines always run)")
    p.add_argument("--budget", choices=list(BUDGETS), default="default")
    p.add_argument("--suite", default=DEFAULT_SUITE, help="pairs directory (default eval/pairs)")
    p.add_argument("--max-enum", type=int, default=200000)
    p.add_argument("--min-recall", type=float, default=0.0, help="exit 1 if recall is below this (0..1)")
    p.add_argument("--strict", action="store_true", help="exit 1 on any false positive or unclean baseline")
    p.add_argument("--json", action="store_true", help="print the results document instead of the table")
    p.add_argument("--save", nargs="?", const="", default=None, metavar="PATH",
                   help="write the results JSON (default eval/results/<budget>-seed-<seed>.json)")
    p.add_argument("--keep", action="store_true", help="keep the temporary work dir when --out is not given")
    common(p)
    # --out is the scratch work dir here (default: a temp dir, removed afterwards)
    p.set_defaults(fn=cmd_eval, out=None)
