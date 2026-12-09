# Architecture

Isomorph is two things that each do what they're good at:

- **The skill** (`skills/isomorph/SKILL.md`): a frontier model reads both
  codebases, aligns them, writes contracts, declares what "equal" means, and
  constructs reasoned attacks. Judgement lives here.
- **The engine** (`isomorph/`, run as `bin/isomorph`): stdlib-only Python
  plus a Node worker. It executes both sides in sandboxed workers, compares,
  searches, shrinks, rechecks, maps boundaries, and writes every piece of
  evidence. Determinism and honesty live here.

The rule between them: **the model never writes an outcome.** Every
execution result in the report was produced and logged by the engine; every
model judgement (root cause, severity, blast radius) is labelled
model-asserted and its `file:line` citations are checked.

```
 init → align → contracts → spec → probe → enumerate + fuzz → attacks → triage → annotate → report → audit
 (eng)  (model)  (model)   (model) (eng)       (eng)         (model→eng)  (eng)    (model)    (eng)   (eng)
```

## Engine modules

| Module | Role |
|---|---|
| `codec.py` | Tagged JSON so values survive the language boundary: NaN, ±Inf, -0.0, ints past 2^53, BigInt, `undefined`, bytes, tuples, sets, maps with non-string keys, errors, class instances |
| `workers.py`, `workers/` | One long-lived worker per side (`py_worker.py`, `node_worker.mjs`), loaded once, JSON lines over dedicated pipe fds so target `print`/`console.log` can't corrupt results |
| `spec.py` | Pair spec: targets, declarative adapters (arg order, options object, kwargs, result path, method renames), manifest hashes |
| `schema.py` | Input DSL: seeded generation, edge pools, exhaustive enumeration, mutation, shrink candidates, feature extraction |
| `predicates.py` | The only place comparison happens; ULP accounting; divergence signatures |
| `prng.py` | splitmix64, per-case streams from `sha256(seed\|pair\|stream\|index)` |
| `engine.py` | Search, shrink, fresh-worker recheck, boundary mapping, probe, enumeration, attack execution, evidence stores |
| `pipeline.py` | Command orchestration, triage, repro files |
| `report.py` | REPORT.md / report.json from logs; ledger; annotation checks; `audit` |
| `emit.py`, `drift.py` | Regression-test emission; baseline + drift alarm |
| `evalsuite.py` | Seeded-mutation benchmark runner (Gate 2) |

## Sandbox

A seatbelt, not a prison — run untrusted code in a container.

- cwd is a scratch dir; `HOME`/`TMPDIR` point there; environment scrubbed
  (`TZ=UTC`, `LC_ALL=C`, `PYTHONHASHSEED=0`, `PYTHONDONTWRITEBYTECODE=1` so
  no `__pycache__` lands in a pinned tree)
- network: `unshare -rn` (empty network namespace) when the kernel allows
  it, else in-process socket/fetch stubs; the level is recorded in
  `meta.json`
- memory (`RLIMIT_AS`, `--max-old-space-size`), file size, no core dumps
- per-case timeout; the worker is killed and respawned on a hang
- target code is imported, never shell-interpolated; `Math.random` and
  Python `random` are seed-pinned in the workers

## Search

Per pair, in order:

1. **Probe.** Each side against itself: warm repeat and fresh-vs-warm. A
   side that disagrees with itself (hidden state, randomness, time) makes
   the pair UNVERIFIABLE; any split it shows is demoted to noise.
2. **Enumeration.** Every finite `domain` in the spec, exhaustively, with a
   digest of the inputs covered. If the whole input schema is finite and
   fits the budget, it is enumerated instead of sampled. This is the only
   source of the word "proven."
3. **Fuzz.** Structured edges (each field at each edge value; list lengths
   around every int field, e.g. `period-1, period, period+1`; ties,
   sorted/reversed, edge at start/middle/end), then seeded random with a
   size ramp, interleaved with **novelty-guided mutation**: inputs that
   produced a new output shape, error class, or a tolerance near-miss join
   a corpus and get mutated.
4. **Attacks.** Model-written hypotheses with a predicted diff class; the
   engine executes, scores right-reason, and logs.

Budgets count cases, never wall-clock, so results are reproducible.

## Triage

Every divergence gets a **signature**: `sha256(pair, kind_a, kind_b,
index-normalised path, diff class)`. Signatures cluster duplicates, survive
across commits (no line numbers), and drive drift diffing. Per signature:

- **Shrink:** greedy delta-debugging to a fixpoint (ddmin list chunks,
  drop keys/ops, ints toward 0, floats toward short forms), preserving the
  signature so it can't slide onto a different bug.
- **Recheck:** re-run in fresh workers. Must reproduce every time, else
  UNVERIFIABLE (state-dependent or flaky). Timeouts and crashes are rechecked
  at 2× timeout and are never counted as divergence.
- **Boundary map:** for each numeric leaf, walk outward from the split and
  bisect to the adjacent (split, agree) pair — on floats, in ordered
  bit-pattern space, so it terminates at adjacent doubles. Labelled
  "observed"; interior samples check monotonicity.
- **Region features:** a fixed predicate library (`has_nan`,
  `has_duplicates`, `has_x5_float`, `has_astral`, …) counted over divergent
  vs agreeing cases. Raw counts only.

## Evidence (`isomorph-report/`)

```
meta.json                 commits, runtimes, seed, sandbox level
alignment-map.md          model
contracts/<pair>.md       model
specs/<pair>.json         model
attacks/round-N.jsonl     model (hypotheses + inputs, no outcomes)
annotations.json          model (root cause, severity, blast radius)
runs/<pair>/
  manifest.json           sha256 of spec, targets, generator, engine; seed
  spec.json               spec with absolute roots (the run dir stands alone)
  probe.json              self-consistency results
  cases.jsonl             every executed case; full record when non-equal or novel
  findings.json           clusters: shrunk input, recheck, boundaries, features
  summary.json            counts per origin, ULP histogram, feature table
  attack-log.jsonl        engine outcomes for every attack
  enum-<domain>.json      exhaustive results + input digest
repros/<pair>-<class>-<sig>.json   one runnable repro per confirmed divergence
REPORT.md, report.json    generated from the above
audit.json                every claim recomputed; every repro replayed
```

## Verdict semantics

| Verdict | Meaning | Trust model |
|---|---|---|
| DIVERGENCE | a confirmed signature: reproduced in fresh workers every time | self-proving — run the repro |
| NO DIVERGENCE FOUND | proven domains and/or survived the logged budget | evidence graded by budget; never "equivalent" |
| UNVERIFIABLE | probe failed, nothing executed, or agreement was vacuous (both sides error) | honest refusal, with the reason |

A NO DIVERGENCE FOUND report always shows the float slack: the declared
tolerance in ULP terms next to the largest ULP gap actually observed, so a
tolerance loose enough to hide a bug is visible.

## Why a frontier model is load-bearing

Alignment across languages, contract extraction from two codebases at once,
and attack construction from a semantic diff are open-ended reasoning tasks.
The engine finds what structured search can reach; the ledger in every
report shows which root causes were hit **only** by reasoned attacks. If
that number stays at zero across the eval suite, the plan's kill gates say
so out loud.

## Self-verification

- `selftest`: codec round-trip through real workers; PRNG known answers.
- `tests/`: engine unit and end-to-end tests, including determinism (two
  runs, same seed → identical findings).
- `eval/` (Gate 2): dual implementations with planted mutations, scored
  mechanically: a mutant counts as detected only if the repro splits the
  mutant pair and agrees on the unmutated pair.
- `audit`: recomputes every report claim from the logs.
