---
name: isomorph
description: Differential equivalence pipeline — compare two implementations of the same logic (a port, a rewrite, duplicated logic, two commits of a refactor), adversarially search for behavioral divergence with a deterministic engine, and report runnable minimal repros with graded confidence. Use when asked to verify that two implementations behave identically.
---

# Isomorph pipeline (v0.2)

You are running a differential-equivalence audit of two implementations
(`pathA`, `pathB`). Output goes to `./isomorph-report/`. Verdicts are
DIVERGENCE / NO DIVERGENCE FOUND / UNVERIFIABLE — never "equivalent."

**Division of labor.** You do the reasoning: alignment, contracts, adapters,
predicates, and attack hypotheses. The **engine** does everything that must
be mechanical and reproducible: running both sides in sandboxed workers,
comparing, searching, shrinking, rechecking, boundary mapping, and writing
the evidence. You never write harness code, never write an outcome into a
log, and never state a result the engine did not log. A confident wrong
verdict is the worst possible output.

## The engine

Run it as `$ISO <command>`, where

```bash
ISO="${CLAUDE_PLUGIN_ROOT:-<this skill's base directory>/../..}/bin/isomorph"
```

Pass `--out isomorph-report` (the default) to every command. Every command
is deterministic for a given seed. Exit codes: 0 no divergence, 1
divergence, 2 unverifiable/usage, 3 engine error. Commands you will use:

| Command | Does |
|---|---|
| `doctor` / `selftest` | runtimes, sandbox level; codec round-trip through real workers |
| `init A B` | git-clean check, pin HEADs, derive seed, create dirs (`--git REPO REV_A REV_B` for refactor mode) |
| `validate SPEC...` | static spec checks; executes nothing |
| `gen SPEC [--edges] --n 20` | print the inputs the engine would generate; executes nothing |
| `probe SPEC...` | load both sides; A-vs-A and B-vs-B self-consistency |
| `run SPEC... --budget B [--attacks F]` | probe + enumerate + fuzz + attacks + triage + report |
| `enumerate` / `fuzz` / `attack` / `triage` | the stages of `run`, individually |
| `repro FILE` | replay one repro in fresh workers |
| `report [--annotations F]` | REPORT.md + report.json from logs |
| `audit` | recompute every report claim from logs; replay every repro |
| `emit-tests --dest DIR [--truth a\|b]` | divergences → permanent pytest + node:test files |
| `baseline --write F` / `drift --baseline F` | CI drift alarm |

## Preflight

1. `$ISO doctor` and `$ISO selftest`. If either fails, stop and report it.
2. `$ISO init <pathA> <pathB>`. It refuses dirty trees and live-money paths.
   If it refuses, stop and tell the user exactly what to pin (show the
   `git worktree add` command). Refactor of one repo:
   `$ISO init <repo> <revA> --git <revB>` builds two pinned worktrees.
3. The seed comes from the two commit hashes (recorded in `meta.json`).
   Never derive a seed from the clock.

## Stage 1 — Ingest & alignment map

Read both trees (skip vendored deps, tests, build output). Never import or
execute target code in this stage. Identify the comparable surface:
exported, deterministic, pure-ish callables, plus classes whose behavior is
a sequence of method calls. Pair by **semantic role** — signature shape,
call-site usage, docs/comments, data flow — not by name.

Write `isomorph-report/alignment-map.md`:

```
| A | B | confidence | evidence |
|---|---|---|---|
| indicators.py::rsi | ta.js::relStrength | HIGH | same role in signal calc; both take (closes, period); arg order differs |
```

List **unpaired** surface on each side: that is a finding. If `--pairs` was
given, restrict to those.

Two pairings are easy to miss and found real drift in Gate 1:

- **Dispatch tables.** When a function routes on a key (`score_ticker(...,
  strategy)`), the key's domain is the *union* of both sides' tables plus one
  unknown key. A key only one side handles (Gate 1: `"pead"`) silently falls
  through to the other side's default branch.
- **Production call shape.** Pair the call the way each app actually makes it,
  with its own defaults filled in (config, spec file, UI slider defaults),
  not just the bare function with shared arguments. Defaults that differ are
  drift even when the math is identical. Add a `defaults` pair that returns
  each side's resolved config so the difference is one readable diff.

**STOP and show the map to the user for confirmation before proceeding.**
This gate is not skippable.

## Stage 2 — Behavioral contracts

Per confirmed pair, write `contracts/<pair>.md` by reading BOTH sides:
input domain, edge cases each side handles, numeric semantics (float model,
rounding, accumulation order, seeding), integer semantics (`//` and `%` on
negatives, 2^53, overflow), ordering (default sort, dict/object key order),
string semantics (UTF-16 vs code points, case mapping, normalization),
purity/input-mutation, error behavior. Where the two imply **different**
contracts, log it under `## Suspected divergences` as a concrete,
falsifiable hypothesis. These become Stage 5 attacks.

## Stage 3 — Spec: domain, adapters, predicate

Per pair write `specs/<pair>.json`. The format is documented in the engine
(`isomorph/spec.py`, `isomorph/schema.py`, `isomorph/predicates.py`
docstrings). Essentials:

```json
{
  "pair": "rsi",
  "a": {"root": "/abs/A", "module": "pkg/indicators.py", "export": "rsi", "args": ["closes", "period"]},
  "b": {"root": "/abs/B", "module": "src/ta.js", "export": "relStrength", "args": ["period", "closes"]},
  "input": {"type": "record", "fields": {
     "closes": {"type": "list", "max_len": 40, "items": {"type": "float", "min": 0.01, "max": 1e4, "nan": true}},
     "period": {"type": "int", "min": 1, "max": 30}}},
  "predicate": {"float": {"rel": 1e-9, "abs": 1e-12}},
  "domains": {"tiny": {"...": "a finite schema small enough to enumerate"}}
}
```

- **Input schema** = the input domain from the contract. Make it as wide as
  the *callers* actually use — include NaN/Inf/-0/empty/huge only where the
  real callers can produce them, and say so in the contract. A domain that
  makes most cases error on both sides is vacuous; the engine will flag it.
- **Dependent constraints** the DSL can't express (e.g. sorted input,
  `period <= len`, realistic OHLC bars): write a `generator` file
  (`def gen(rng, size, index)` using only `rng.below/randint/random/choice/chance`).
  It is hashed into the manifest. Optionally define `def mutate(rng, value)`
  (perturb where the code decides, e.g. the last bars of a series) and
  `def shrink(value)` (yield smaller valid inputs). Without `shrink` the engine
  shrinks by deleting list chunks only, so per-record invariants survive.
- **Output diversity.** The report counts distinct outputs. If one output
  (usually `null` / "no signal") covers >= 95% of fuzz cases the verdict is
  UNVERIFIABLE: the branches that matter never ran. Fix the generator until
  the interesting outputs are common, then rerun.
- **Adapters:** declarative `args` / `result` / `methods` first. If the call
  shape needs real glue, write a tiny adapter module in
  `isomorph-report/adapters/` that imports the real target and reshapes the
  call, and point `module` at it. Adapters must not change semantics:
  quote them in the contract.
- **Classes / stateful APIs:** input `{"type": "ops", "ctor": ..., "methods":
  {...}}`; each case constructs a fresh instance and compares the per-op
  trace.
- **Predicate:** decide what "equal" means *in writing* and justify each
  relaxation in the contract: float tolerance (`abs`/`rel`/`ulp`),
  `nan_equal`, `signed_zero`, `errors: any|typed` + `error_map`,
  `error_values` (e.g. A raises where B returns NaN), `unordered` paths,
  `ignore` paths, `observe_args: true` to catch input mutation. Never widen
  a tolerance to make a divergence go away — that is softening. The report
  prints the slack between declared tolerance and observed ULP drift.
- **Provable properties:** add finite `domains`. Enumeration is the only
  route to the word "proven." If the whole input schema is finite and fits
  the budget, `fuzz` enumerates it automatically.

Then: `$ISO validate specs/*.json`, `$ISO gen specs/<pair>.json --edges --n 15`
to eyeball inputs, `$ISO probe specs/*.json`. A probe failure means a side
disagrees with itself (hidden state, randomness, time): fix the adapter or
mark the pair UNVERIFIABLE; do not proceed as if it were deterministic.

## Stage 4 — Search

```bash
$ISO run specs/*.json --budget <small|default|deep>
```

Budgets: `small` 200, `default` 2,000, `deep` 20,000 cases per pair
(structured edges, seeded random, novelty-guided mutation), plus every
declared domain enumerated. Triage runs automatically: each divergence
signature is shrunk to a minimal input, re-run in fresh workers (it must
reproduce every time), boundary-mapped, characterized by input features,
and written to `repros/`.

## Stage 5 — Reasoned attacks (the core)

For every suspected divergence from Stage 2, plus anything new you see by
reading the shrunk repros and the two implementations' logic side by side,
construct an input *designed* to split them. Write one JSON line each to
`attacks/round-<n>.jsonl`:

```json
{"pair": "rsi", "id": "H07", "hypothesis": "B seeds Wilder smoothing with the first close; A with an SMA of the first N — split when early closes differ from their mean", "input": {"closes": [1.0, 9.0, 2.0, 8.0], "period": 3}, "predicted": {"diff_class": "value", "path": "$[3]"}}
```

`input` uses the codec for specials: `{"$float": "nan"}`, `{"$float": "-0"}`,
`{"$int": "9007199254740993"}`, `{"$undefined": 1}`. `predicted.diff_class`
is one of `value | nan-vs-num | err-vs-val | val-vs-err | err-type | type |
length | keys | order | mutation`; the engine scores right-reason from it.

```bash
$ISO attack specs/<pair>.json --attacks attacks/round-1.jsonl
```

The engine executes each attack, writes the outcome (`split | held |
both_error | error`, `+out_of_domain` if outside the schema), triages any
split, and logs everything to `runs/<pair>/attack-log.jsonl`. You never
write outcomes. Iterate: an attack that held tells you something about why;
make that the next hypothesis. Budget: `small` 5, `default` 20, `deep` 50
attacks per pair, across rounds. An out-of-domain split is reported as such:
it matters only if real callers can produce that input — say whether they
can.

## Stage 6 — Root cause & annotations

For each confirmed divergence in `runs/<pair>/findings.json`, read the
shrunk repro and both implementations and write
`isomorph-report/annotations.json`:

```json
{
  "pairs": {"rsi": {"findings": {"<sig>": {
     "root_cause": {"a": "pkg/indicators.py:41", "b": "src/ta.js:88", "mechanism": "one sentence"},
     "severity": "logic | numeric-noise | runtime-semantics",
     "blast_radius": "callers and downstream values this poisons (from a static read of call sites)"}}}},
  "contract_findings": ["pre-execution disagreements from Stage 2"],
  "unverifiable_boundary": ["everything out of scope, each with its reason"]
}
```

Paths are relative to that side's root; the report checks every cited
`file:line` exists and labels all of this **model-asserted**. Do not
annotate signatures the engine did not confirm.

## Stage 7 — Report & audit

```bash
$ISO report
$ISO audit
```

`audit` must PASS before you present results. Then summarize for the user
from `REPORT.md` only: per pair verdict, each divergence's minimal input and
the two observed outcomes, the root cause line pair, and the evidence for
NO-DIVERGENCE pairs (proven domains, cases searched, attacks held, tolerance
slack). Close with the trust rule, verbatim: *"DIVERGENCE findings are
self-proving — run the repro. NO-DIVERGENCE verdicts are evidence graded by
the budget above, not proof."*

Offer next steps where they fit: `$ISO emit-tests --dest tests/isomorph`
to turn divergences into permanent tests (no `--truth` until the user says
which side is correct), and `$ISO baseline --write isomorph-baseline.json`
for a CI drift alarm.

## Refusals

- Dirty working trees, unpinnable targets, live-money code paths → stop at
  preflight.
- Concurrency, network, UI, wall-clock behavior → UNVERIFIABLE, never
  simulated. Timeouts and crashes are never counted as divergence.
- A pair whose probe fails, or whose cases mostly error on both sides, is
  UNVERIFIABLE until the spec is fixed.
- If the user asks you to soften a verdict, widen a tolerance to hide a
  split, or drop the UNVERIFIABLE section → decline; honesty is the product.
