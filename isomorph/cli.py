"""isomorph CLI.  python3 -m isomorph <command> ...

Exit codes: 0 ok / no divergence, 1 divergence found, 2 unverifiable or
usage error, 3 engine error.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import traceback

from . import __version__, codec, schema
from . import spec as specmod
from .engine import BUDGETS, load_json, save_json
from .prng import Rng, splitmix_vectors

DEFAULT_OUT = "isomorph-report"


def _p(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _runtime_versions() -> dict:
    out = {"python": platform.python_version()}
    node = shutil.which("node")
    if node:
        try:
            out["node"] = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            out["node"] = "unavailable"
    else:
        out["node"] = "missing"
    return out


# ------------------------------------------------------------------ commands

def cmd_doctor(a) -> int:
    from .workers import network_isolation

    rt = _runtime_versions()
    net = network_isolation()
    ok = sys.version_info >= (3, 10) and rt.get("node", "missing").startswith("v")
    node_major = int(rt["node"][1:].split(".")[0]) if rt.get("node", "").startswith("v") else 0
    print(json.dumps({"engine": __version__, "runtimes": rt, "network_isolation": net,
                      "python_ok": sys.version_info >= (3, 10), "node_ok": node_major >= 20,
                      "platform": platform.platform()}, indent=1))
    if net != "namespace":
        _p("note: network isolation is best-effort stubs (no `unshare -rn`); run untrusted code in a container")
    return 0 if ok and node_major >= 20 else 2


def cmd_selftest(a) -> int:
    """Codec round-trip through a real node worker + PRNG known answers."""
    import tempfile

    from .workers import Worker, make_scratch

    fails = []
    vec = splitmix_vectors()
    if vec != [6457827717110365317, 3203168211198807973, 9817491932198370423]:
        fails.append(f"splitmix64 vectors changed: {vec}")
    samples = [0, -1, 2**53 - 1, 2**60, 1.5, -0.0, float("nan"), float("inf"), float("-inf"), 5e-324, "",
               "é😀\u0000", [], [1, [2, [3]]], {"a": 1, "$b": 2}, {1: "x"}, None, True, (1, 2), b"\x00\xff",
               codec.UNDEFINED]
    with tempfile.TemporaryDirectory() as d:
        with open(os.path.join(d, "echo.mjs"), "w") as f:
            f.write("export const echo = (x) => x;\n")
        with open(os.path.join(d, "echo.py"), "w") as f:
            f.write("def echo(x):\n    return x\n")
        from .predicates import Predicate

        pred = Predicate({"signed_zero": True})
        for mod in ("echo.mjs", "echo.py"):
            w = Worker({"root": d, "module": mod, "export": "echo"}, make_scratch(), 1)
            try:
                for s in samples:
                    r = w.call({"args": [codec.encode(s)]})
                    got = codec.decode(r.get("value")) if r["status"] == "ok" else r
                    exp = s
                    if mod == "echo.mjs" and isinstance(s, int) and abs(s) > 2**53:
                        exp = float(s)  # JS Number is lossy above 2^53 — by design
                    if mod == "echo.mjs" and isinstance(s, tuple):
                        exp = list(s)
                    v = pred.compare(exp, got)
                    if not v.equal:
                        fails.append(f"{mod}: {codec.pretty(s)} -> {codec.pretty(got)} ({v.diff_class})")
            finally:
                w.close()
    a1 = [schema.generate({"type": "list", "items": {"type": "float"}}, Rng.for_case(7, "p", "rand", i)) for i in range(5)]
    a2 = [schema.generate({"type": "list", "items": {"type": "float"}}, Rng.for_case(7, "p", "rand", i)) for i in range(5)]
    if codec.canonical_key(codec.encode(a1)) != codec.canonical_key(codec.encode(a2)):
        fails.append("generation is not deterministic")
    for f in fails:
        print("FAIL", f)
    print("selftest:", "ok" if not fails else f"{len(fails)} failures")
    return 0 if not fails else 3


def cmd_init(a) -> int:
    from .pipeline import FORBIDDEN_PATH_PARTS, git_info
    from .workers import network_isolation

    os.makedirs(a.out, exist_ok=True)
    paths = [a.path_a, a.path_b]
    if a.git:
        paths = _make_worktrees(a)
    for p in paths:
        if any(x in os.path.abspath(p) for x in FORBIDDEN_PATH_PARTS):
            _p(f"refused: {p} is live-money code and is never an execution target")
            return 2
    ga, gb = git_info(paths[0]), git_info(paths[1])
    problems = []
    for side, g in (("A", ga), ("B", gb)):
        if not os.path.isdir(g["path"]):
            problems.append(f"{side}: {g['path']} is not a directory")
        elif not g["git"]:
            problems.append(f"{side}: {g['path']} is not a git checkout; pin it (see docs/INSTALL.md)")
        elif not g["clean"]:
            problems.append(f"{side}: working tree is dirty: {', '.join(g['dirty_files'][:5])}")
    if problems and not a.allow_dirty:
        for p in problems:
            _p("refused: " + p)
        _p("pin both sides to clean commits (git worktree add ...) or pass --allow-dirty to record the risk")
        return 2
    seed = a.seed or (f"{ga['head']}:{gb['head']}" if ga.get("head") and gb.get("head") else "isomorph-default")
    meta = {"engine": __version__, "a": ga, "b": gb, "seed": seed, "runtimes": _runtime_versions(),
            "network": network_isolation(), "budget": a.budget, "allow_dirty": bool(problems),
            "problems": problems}
    for sub in ("contracts", "specs", "repros", "runs", "adapters", "attacks"):
        os.makedirs(os.path.join(a.out, sub), exist_ok=True)
    save_json(os.path.join(a.out, "meta.json"), meta)
    print(json.dumps(meta, indent=1))
    return 0


def _make_worktrees(a) -> list[str]:
    """Refactor mode: --git REPO REV_A REV_B -> two pinned scratch worktrees."""
    repo, rev_a, rev_b = a.path_a, a.path_b, a.git
    base = os.path.abspath(os.path.join(a.out, "worktrees"))
    os.makedirs(base, exist_ok=True)
    out = []
    for label, rev in (("A", rev_a), ("B", rev_b)):
        dest = os.path.join(base, label)
        if os.path.exists(dest):
            subprocess.run(["git", "-C", repo, "worktree", "remove", "--force", dest], capture_output=True)
            shutil.rmtree(dest, ignore_errors=True)
        r = subprocess.run(["git", "-C", repo, "worktree", "add", "--detach", dest, rev], capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit(f"git worktree add {rev} failed: {r.stderr.strip()}")
        out.append(dest)
    _p(f"worktrees: A={out[0]} ({rev_a})  B={out[1]} ({rev_b})")
    return out


def cmd_validate(a) -> int:
    rc = 0
    for path in a.specs:
        try:
            spec = specmod.load(path)
            warns = specmod.validate(spec)
            size = schema.domain_size(spec["input"])
            print(f"ok   {path}  pair={spec['pair']}  input domain={'infinite' if size is None else size}")
            for w in warns:
                print(f"     warning: {w}")
        except (specmod.SpecError, OSError) as e:
            print(f"FAIL {path}: {e}")
            rc = 2
    return rc


def _session(a, path):
    from .pipeline import Session

    return Session(path, a.out, getattr(a, "seed", None), log=_p if not getattr(a, "quiet", False) else (lambda s: None))


def cmd_probe(a) -> int:
    rc = 0
    for path in a.specs:
        s = _session(a, path)
        try:
            r = s.probe()
            print(json.dumps({"pair": s.pair.name, **r}, indent=1, ensure_ascii=False))
            rc = max(rc, 0 if r["self_consistent"] else 2)
        finally:
            s.close()
    return rc


def cmd_gen(a) -> int:
    spec = specmod.load(a.spec)
    from .engine import Pair

    class _P(Pair):  # generation only: never start workers
        def __init__(self, spec, seed):
            from .prng import derive

            self.spec, self.name, self.schema = spec, spec["pair"], spec["input"]
            self.seed = derive(seed)
            self.user_gen, self.user_mut, self.user_shrink = specmod.load_generator(spec)

    from .pipeline import resolve_seed

    p = _P(spec, resolve_seed(a.out, spec, a.seed))
    if a.edges:
        for i, v in enumerate(p.structured_edges()):
            if i >= a.n:
                break
            print(json.dumps(codec.encode(v), ensure_ascii=False))
    else:
        for i in range(a.n):
            print(json.dumps(codec.encode(p.gen_random(i, a.n)), ensure_ascii=False))
    return 0


def cmd_fuzz(a) -> int:
    rc = 0
    for path in a.specs:
        s = _session(a, path)
        try:
            if not os.path.exists(os.path.join(s.dir, "probe.json")) or a.reprobe:
                pr = s.probe()
                if not pr["self_consistent"]:
                    _p(f"{s.pair.name}: probe failed (a side disagrees with itself); verdict will be UNVERIFIABLE")
            r = s.fuzz(a.budget, a.cases)
            _p(f"{s.pair.name}: {r['cases']} cases at {r['cases_per_sec']}/s, {len(s.findings.items)} signatures")
            if not a.no_triage:
                s.triage(map_boundaries=not a.no_map)
            rc = max(rc, _rc_for(s))
        finally:
            s.close()
    return rc


def cmd_enumerate(a) -> int:
    rc = 0
    for path in a.specs:
        s = _session(a, path)
        try:
            domains = [a.domain] if a.domain else list((s.spec.get("domains") or {}).keys())
            if not domains:
                _p(f"{s.pair.name}: spec has no domains to enumerate")
            for d in domains:
                r = s.enumerate(d, a.max)
                print(json.dumps({"pair": s.pair.name, **{k: v for k, v in r.items() if k != "schema"}}, ensure_ascii=False))
            if not a.no_triage:
                s.triage(map_boundaries=not a.no_map)
            rc = max(rc, _rc_for(s))
        finally:
            s.close()
    return rc


def cmd_attack(a) -> int:
    s = _session(a, a.spec)
    try:
        recs = s.attack(a.attacks)
        for r in recs:
            print(json.dumps({k: r[k] for k in ("id", "outcome", "diff_class", "path", "right_reason", "a", "b")},
                             ensure_ascii=False))
        if not a.no_triage:
            s.triage(map_boundaries=not a.no_map)
        return _rc_for(s)
    finally:
        s.close()


def cmd_triage(a) -> int:
    rc = 0
    for path in a.specs:
        s = _session(a, path)
        try:
            s.triage(map_boundaries=not a.no_map, force=a.force)
            rc = max(rc, _rc_for(s))
        finally:
            s.close()
    return rc


def cmd_run(a) -> int:
    """Everything mechanical for each spec: probe, enumerate, fuzz, attacks, triage, report."""
    rc = 0
    for path in a.specs:
        s = _session(a, path)
        try:
            pr = s.probe()
            if not pr["self_consistent"]:
                _p(f"{s.pair.name}: a side disagrees with itself; continuing, verdict will be UNVERIFIABLE")
            for d in (s.spec.get("domains") or {}):
                r = s.enumerate(d, a.max_enum)
                _p(f"{s.pair.name}: domain {d}: {r['status']}")
            s.fuzz(a.budget, a.cases)
            if a.attacks and os.path.exists(a.attacks):
                s.attack(a.attacks)
            s.triage(map_boundaries=not a.no_map)
            rc = max(rc, _rc_for(s))
        finally:
            s.close()
    from .report import build

    rep = build(a.out)
    _print_verdicts(rep)
    return rc


def cmd_repro(a) -> int:
    from .pipeline import replay_repro

    r = replay_repro(a.file, a.out)
    print(json.dumps(r, indent=1, ensure_ascii=False))
    return 1 if r["reproduced"] else 0


def cmd_report(a) -> int:
    from .report import build

    rep = build(a.out, a.annotations)
    _print_verdicts(rep)
    print(f"wrote {os.path.join(a.out, 'REPORT.md')} and report.json")
    verdicts = {p["verdict"] for p in rep["pairs"]}
    return 1 if "DIVERGENCE" in verdicts else (2 if "UNVERIFIABLE" in verdicts else 0)


def cmd_audit(a) -> int:
    from .report import audit

    r = audit(a.out, replay=not a.no_replay)
    for c in r["checks"]:
        print(("ok   " if c["ok"] else "FAIL ") + c["check"])
    print("audit:", "PASS" if r["ok"] else "FAIL")
    return 0 if r["ok"] else 3


def _rc_for(s) -> int:
    st = {f.get("status") for f in s.findings.items.values()}
    return 1 if "confirmed" in st else 0


def _print_verdicts(rep: dict) -> None:
    for p in rep["pairs"]:
        n = len(p["divergences"])
        _p(f"  {p['pair']:<28} {p['verdict']}" + (f"  ({n} root cause{'s' * (n != 1)})" if n else ""))


# ------------------------------------------------------------------ parser

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="isomorph", description="Deterministic differential engine for the Isomorph skill.")
    ap.add_argument("--version", action="version", version=f"isomorph {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, seed=True):
        p.add_argument("--out", default=DEFAULT_OUT, help="report directory (default ./isomorph-report)")
        if seed:
            p.add_argument("--seed", default=None, help="override the run seed (default: meta.json / spec)")
        p.add_argument("--quiet", action="store_true")

    p = sub.add_parser("doctor", help="check runtimes and sandbox level")
    p.set_defaults(fn=cmd_doctor)
    p = sub.add_parser("selftest", help="codec round-trip through real workers; PRNG known answers")
    p.set_defaults(fn=cmd_selftest)

    p = sub.add_parser("init", help="preflight: git-clean check, pin heads, derive seed, create report dirs")
    p.add_argument("path_a")
    p.add_argument("path_b")
    p.add_argument("--git", metavar="REV_B", help="refactor mode: path_a is a repo, path_b is REV_A, this is REV_B")
    p.add_argument("--allow-dirty", action="store_true")
    p.add_argument("--budget", default="default", choices=list(BUDGETS))
    common(p)
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("validate", help="static spec checks; executes nothing")
    p.add_argument("specs", nargs="+")
    p.set_defaults(fn=cmd_validate)

    p = sub.add_parser("probe", help="load both sides; A-vs-A and B-vs-B self-consistency")
    p.add_argument("specs", nargs="+")
    common(p)
    p.set_defaults(fn=cmd_probe)

    p = sub.add_parser("gen", help="print generated inputs (no execution)")
    p.add_argument("spec")
    p.add_argument("--n", type=int, default=20)
    p.add_argument("--edges", action="store_true", help="print structured edge cases instead of random ones")
    common(p)
    p.set_defaults(fn=cmd_gen)

    for name, fn, hlp in (("fuzz", cmd_fuzz, "edge + random + novelty-guided search, then triage"),):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("specs", nargs="+")
        p.add_argument("--budget", choices=list(BUDGETS), default=None)
        p.add_argument("--cases", type=int, default=None)
        p.add_argument("--reprobe", action="store_true")
        p.add_argument("--no-triage", action="store_true")
        p.add_argument("--no-map", action="store_true", help="skip boundary mapping")
        common(p)
        p.set_defaults(fn=fn)

    p = sub.add_parser("enumerate", help="exhaustively run a finite domain (the only 'proven' claims)")
    p.add_argument("specs", nargs="+")
    p.add_argument("--domain", default=None)
    p.add_argument("--max", type=int, default=200000)
    p.add_argument("--no-triage", action="store_true")
    p.add_argument("--no-map", action="store_true")
    common(p)
    p.set_defaults(fn=cmd_enumerate)

    p = sub.add_parser("attack", help="execute model-written attacks (JSONL) and log engine outcomes")
    p.add_argument("spec")
    p.add_argument("--attacks", required=True)
    p.add_argument("--no-triage", action="store_true")
    p.add_argument("--no-map", action="store_true")
    common(p)
    p.set_defaults(fn=cmd_attack)

    p = sub.add_parser("triage", help="shrink, recheck in fresh workers, map boundaries, write repros")
    p.add_argument("specs", nargs="+")
    p.add_argument("--force", action="store_true")
    p.add_argument("--no-map", action="store_true")
    common(p)
    p.set_defaults(fn=cmd_triage)

    p = sub.add_parser("run", help="probe + enumerate + fuzz + attacks + triage + report, per spec")
    p.add_argument("specs", nargs="+")
    p.add_argument("--budget", choices=list(BUDGETS), default="default")
    p.add_argument("--cases", type=int, default=None)
    p.add_argument("--attacks", default=None)
    p.add_argument("--max-enum", type=int, default=200000)
    p.add_argument("--no-map", action="store_true")
    common(p)
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("repro", help="re-run one repro file in fresh workers")
    p.add_argument("file")
    common(p, seed=False)
    p.set_defaults(fn=cmd_repro)

    p = sub.add_parser("report", help="write REPORT.md + report.json from the logs")
    p.add_argument("--annotations", default=None, help="model-asserted root causes etc. (default <out>/annotations.json)")
    common(p, seed=False)
    p.set_defaults(fn=cmd_report)

    p = sub.add_parser("audit", help="recompute every report claim from logs; replay every repro")
    p.add_argument("--no-replay", action="store_true")
    common(p, seed=False)
    p.set_defaults(fn=cmd_audit)

    _register_extensions(sub, common)
    return ap


def _register_extensions(sub, common) -> None:
    """Optional command modules (emit-tests, baseline/drift, eval)."""
    for modname in ("emit", "drift", "evalsuite"):
        try:
            mod = __import__(f"isomorph.{modname}", fromlist=["register"])
        except ImportError:
            continue
        if hasattr(mod, "register"):
            mod.register(sub, common)


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    a = ap.parse_args(argv)
    try:
        return a.fn(a)
    except specmod.SpecError as e:
        _p(f"spec error: {e}")
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return 3


if __name__ == "__main__":
    sys.exit(main())
