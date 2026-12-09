# eval/ — seeded-mutation benchmark (Gate 2)

Mutation-tests Isomorph itself. Each pair is a small, realistic dual
implementation — a Python reference and a faithful Node port — plus a set of
planted mutants. The engine runs on every variant with **no model
involvement** (probe, enumerate declared domains, fuzz, triage), and the
scorer checks mechanically whether each planted bug was found. This suite is
the tool's permanent regression gate: recall or false-positive regressions
block (see `docs/PLAN.md`, Gate 2).

## Run

```bash
bin/isomorph eval                         # all pairs, --budget default, seed "isomorph-eval"
bin/isomorph eval --budget small          # fast (CI-sized)
bin/isomorph eval --budget deep           # 10x default cases
bin/isomorph eval --pairs money,slug --mutants half-up-rounding
bin/isomorph eval --json                  # full results document on stdout
bin/isomorph eval --save                  # also write eval/results/<budget>-seed-<seed>.json
bin/isomorph eval --min-recall 0.85 --strict   # gate: exit 1 on low recall or any false positive
python3 -m pytest eval -q                 # smoke test (one pair, --budget small)
```

`--out DIR` keeps every variant's scratch copy and engine evidence
(`DIR/<pair>/<variant>/{src,out}`); without it a temp dir is used and removed.
Exit codes: 0 ok, 1 gate failed (`--min-recall`, `--strict`), 2 malformed
suite/spec, 3 an engine error on some variant (reported as `ERROR` and counted
as not detected).

## Layout

```
eval/pairs/<name>/
  ref.py           reference implementation (side a)
  port.mjs         faithful port (side b)
  spec.json        pair spec, roots relative ("."); see isomorph/spec.py
  mutants/<id>.json
eval/results/      saved result documents (only with --save)
eval/test_eval_smoke.py
```

| pair | what | input | notes |
|---|---|---|---|
| `semver` | SemVer 2.0.0 precedence `compare(a, b)` | two versions: a known-valid list or free strings | domain `known_pairs` (19×19) is enumerated exhaustively |
| `money` | cart checkout in integer cents: discount, tax (banker's rounding), split across payers | lines, tax bps, discount %, payers | negative unit prices (credits) exercise floor-vs-trunc |
| `slug` | NFKD-fold slugify with a code-point title limit and truncation | unicode title, max_len | alphabet restricted to characters both runtimes' Unicode data agree on |
| `lru` | LRU cache class (get/put/delete/resize/keys) | stateful `ops` traces | |
| `percentile` | linear-interpolated percentile | float list (NaN/inf allowed), p | `observe_args` on (detects input mutation) |

## Scoring

Per pair the scorer runs the **baseline** (unmutated) and then each mutant, each
in its own copy of the pair directory with the mutant's exact-string
replacements applied (every `old` must occur exactly once, or the suite is
rejected as malformed). All variants share one seed, so a mutant is searched
with exactly the inputs the baseline saw until its behavior differs.

- **behavioral mutant → DETECTED** iff the engine has a `confirmed` finding
  (shrunk, then reproduced in fresh workers) **and** that finding's shrunk input,
  replayed in fresh workers against the *unmutated* pair, agrees there — i.e.
  the split is attributable to the mutation. Confirmed findings that also split
  the unmutated pair are flagged `*` (unattributed) and do not count.
  Otherwise **MISSED**.
- **baseline / equivalent mutant → FALSE-POSITIVE** if it has any confirmed
  finding, else **CLEAN**. Baselines must also get the engine verdict
  `NO DIVERGENCE FOUND` (`baselines clean`).
- **recall** = detected / behavioral. **precision** = detected / (detected +
  false-positive variants).
- **1st@case** = `first_case + 1` of the earliest attributable finding: how many
  cases (enumeration cases first, then fuzz edge/random/mutation) the engine
  executed up to the first one that exposed the bug; **origin** is which stage
  produced it.

Determinism: same suite + budget + seed → the same results document, except
the `timing` field (wall clock and `generated_at`), which is kept separate for
that reason. Verified by running `--budget default` twice and diffing.

## Add a pair or a mutant

1. `eval/pairs/<name>/` with `ref.py`, `port.mjs` (20–80 lines each) and
   `spec.json`. Choose the input schema and predicate honestly for what the
   functions promise — do not narrow the domain to dodge a real difference.
2. Verify the baseline is clean at every budget, e.g.
   `bin/isomorph run eval/pairs/<name>/spec.json --out /tmp/x --budget deep --seed s1`
   (and a second seed) → `NO DIVERGENCE FOUND`.
3. Mutants: `mutants/<id>.json`
   ```json
   {"id": "half-up-rounding", "side": "b", "kind": "behavioral",
    "description": "divRound rounds ties up instead of ties-to-even.",
    "replace": [{"old": "exact text, occurring once", "new": "replacement"}]}
   ```
   `kind` is `behavioral` (a real port bug: the engine should find it) or
   `equivalent` (a behavior-preserving refactor within the declared domain: the
   engine must stay quiet). Write mutants as realistic port bugs and do **not**
   re-tune them (or the engine) after seeing whether they are found — misses are
   the signal.
4. `python3 -m pytest eval -q` checks every mutant applies exactly once.

## Current numbers

Seed `isomorph-eval`, engine 0.2.0, Python 3.13 / Node 22. 5 pairs, 20
behavioral + 4 equivalent mutants, 5 baselines. Full documents in
`eval/results/`.

| budget | fuzz cases | recall | false positives | precision | median 1st@case | wall |
|---|---|---|---|---|---|---|
| small | 200 | 18/20 = 90% | 0 / 9 | 100% | 47 | ~17 s |
| default | 2000 | 19/20 = 95% | 0 / 9 | 100% | 47 | ~51 s |
| deep | 20000 | 19/20 = 95% | 0 / 9 | 100% | 47 | ~290 s |

Gate 2 targets: recall ≥ 85% (met at every budget), ≥ 90% of reports
actionable (0 false positives; every detection is a shrunk, fresh-worker
confirmed repro that is clean on the unmutated pair).

**Missed, and why** (where model-reasoned attacks have to add value):

- `semver/leading-zero-major` (all budgets) — the port accepts `01.2.3`. To
  expose it, a free-form string must be a *complete* valid version except for a
  leading zero; character-level random strings essentially never are, and the
  known-valid versions come from an `enum`, which mutation re-draws rather than
  edits. A reader of the grammar would try `01.0.0` immediately.
- `money/odd-check-negative` (small only) — banker's-rounding parity check
  wrong only for a negative subtotal landing exactly on a .5 tie with an odd
  quotient; `default` finds it at case 420.

History: the first measurement (90% at default) also missed
`slug/utf16-length-limit`. That miss exposed an engine bug, not a hard
mutant: the random-size ramp was scaled against all remaining cases although
a third of them go to mutation, so random strings never got past ~2/3 of
`max_len`. Fixing the ramp (not the mutant) moved recall to 95%.
