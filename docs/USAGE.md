# Usage & Use Cases

## The command

```
/isomorph <pathA> <pathB> [--pairs name1,name2] [--budget small|default|deep]
/isomorph --git <repo> <revA> <revB>          # refactor mode: two commits of one repo
```

- `pathA`, `pathB` — roots of the two implementations (pinned checkouts;
  see INSTALL.md).
- `--pairs` — restrict to specific aligned pairs after you've seen the map
  once.
- `--budget` — how hard the search runs: `small` (200 cases + 5 attacks per
  pair) for a smoke pass, `default` (2,000 + 20), `deep` (20,000 + 50) for
  pre-cutover sign-off. Finite domains are always enumerated in full.

Claude does the reading and reasoning; the bundled engine (`bin/isomorph`)
does every execution. You can drive the engine yourself too — every stage
is a command, and every command is deterministic for a seed:

```bash
bin/isomorph run specs/*.json --budget default     # probe, enumerate, fuzz, triage, report
bin/isomorph attack specs/rsi.json --attacks attacks/round-1.jsonl
bin/isomorph repro isomorph-report/repros/rsi-nan-vs-num-a433b92f.json
bin/isomorph audit                                  # recompute every claim, replay every repro
```

Output lands in `./isomorph-report/`:

```
isomorph-report/
  REPORT.md          # the human artifact — read this
  report.json        # same content, machine-readable
  alignment-map.md   # the pairing that was used (you confirmed it)
  contracts/         # one behavioral contract per pair
  specs/             # per pair: targets, input domain, adapters, equality predicate
  attacks/           # the model's hypotheses and inputs (outcomes are engine-written)
  runs/<pair>/       # the evidence: every case, cluster, attack outcome, enumeration
  repros/            # one runnable minimal repro per divergence
  audit.json         # every report claim recomputed from the logs
```

## Reading a verdict

Three verdict classes appear in `REPORT.md`, per pair:

- **DIVERGENCE** — inputs found where the implementations disagree under
  the declared equality predicate, reproduced in fresh worker processes
  every time. Comes with: the minimal input, both observed outcomes, a
  runnable repro, which search strategies hit it, the observed boundary
  (the exact values where the sides go from agreeing to splitting), the
  input features that characterize the divergent region, and (model-asserted)
  root-cause line pair, severity and blast radius.
- **NO DIVERGENCE FOUND** — graded, never absolute: which domains were
  *proven* by exhaustive enumeration, how many inputs and attacks the pair
  *survived*, and how much float slack the tolerance leaves.
- **UNVERIFIABLE** — and why: a side disagrees with itself
  (nondeterminism, hidden state), nothing could execute, or nearly every
  input errored on both sides. Hangs and crashes are listed as unverifiable
  signals, never as divergences. Silence is never a verdict.

**Trust rule:** DIVERGENCE findings are self-proving — run the repro.
NO-DIVERGENCE verdicts are evidence, not proof; weigh them by the printed
budget and property list.

## After a run

- **Make it permanent.** `bin/isomorph emit-tests --dest tests/isomorph`
  writes each divergence as a pytest file and a `node:test` file, skipped
  until you decide which side is right; then `--truth a` (or `b`) makes
  both assert the correct behavior, so the wrong side's test fails until
  it's fixed.
- **Make it a CI alarm.** `bin/isomorph baseline --write isomorph-baseline.json`
  once; then on every run `bin/isomorph drift --baseline isomorph-baseline.json --replay`.
  It exits non-zero on a new divergence signature or weaker evidence; a
  signature that stops appearing is reported as "not reproduced at this
  budget", never as "fixed".

---

## Use cases

### 1. The rewrite cutover (the core case)

You ported a Python service's pricing module to Rust/TypeScript and the
cutover date is real. Golden tests pass on both sides — because both test
suites encode the same author's assumptions.

```
/isomorph ./legacy-python ./new-ts --budget deep
```

What Isomorph adds over your tests: it attacks the *differences in how the
two languages and implementations behave* — float model, ordering, seeding,
error paths, boundary handling — rather than replaying the happy paths you
already thought of. Run it at every release candidate; diff the reports.

### 2. Duplicated logic that must not drift

The same validation/calculation lives twice on purpose: backend Python and
frontend TS (a trading engine and its browser backtester; a tax calculator
on server and client; input validation on mobile and API). Each side evolves
independently and drift is silent until it costs money.

Run Isomorph in CI on a schedule against the two heads, with a committed
baseline (`drift --baseline ... --replay`). The drift exit code *is* the
alarm, and the alignment map only needs confirming when the surface changes.

### 3. Port-of-a-library due diligence

You're about to depend on `somelib-rs`, "a Rust port of somelib.py". Before
trusting it:

```
/isomorph ./somelib.py-src ./somelib-rs-src --pairs the_five_functions_you_use
```

Twenty minutes, and you either get a repro showing where the port disagrees
or a graded statement of what was actually checked.

### 4. Spec conformance between independent implementations

Two teams implemented the same internal spec (a message codec, a fee
schedule, a scoring formula). Neither is "the reference." Isomorph doesn't
care which is right — it finds where they disagree, and the contract stage
often surfaces that the *spec itself* is ambiguous (both sides are
defensible readings). Those contract-level findings come out in stage 2
before anything even executes.

### 5. Refactor safety net within one language

`/isomorph --git <repo> <before> <after>` pins two commits of the *same*
repo into scratch worktrees — pre- and post-refactor. This is differential regression testing without writing a
single test: "prove my refactor changed nothing observable, or show me the
input where it did."

---

## Worked example (real, reproducible)

`examples/ta/` holds a small Python indicator module and its JS port with
the kind of bugs ports really ship. Run it yourself:

```bash
bin/isomorph run examples/ta/specs/*.json --seed demo --out /tmp/iso-demo
```

About 4 seconds later (numbers below are from that exact command):

```
  median                       DIVERGENCE  (2 root causes)
  rsi                          DIVERGENCE  (1 root cause)
```

`REPORT.md` excerpts:

```
### Divergence 1: `nan-vs-num` at `$[1]`
- Input: {"closes": [1.0, 1.0], "period": 1}
- A: [null, 100.0]
- B: [null, NaN]
- Reproduced: 2/2 fresh-worker reruns. Repro: repros/rsi-nan-vs-num-a433b92f.json
- Hit by: enum ×90, edge ×2, mutation ×184, random ×62
- Observed boundary $.closes[0]: splits at 1.0, agrees at 0.9999999999999999 (adjacent values)
- Observed boundary $.period: splits at 1, agrees at 2 (adjacent values)
- Region features: has_duplicates 248/248 divergent vs 422/1752 agreeing
```

The shrinker reduced a 30-bar series to two equal closes. The boundary map
says the split needs *exactly* equal neighbors (one ULP either way agrees),
and the feature table says every divergent case had a repeated value: a
flat window. Python special-cases `avg_loss == 0` to 100; the port computes
`0/0`. That one line pair is the whole fix conversation.

The `median` pair shows two more classic port bugs, each shrunk to three
elements or fewer: `[]` (Python raises, JS returns `undefined`) and
`[0, 45, 5]` (JS's default `sort()` compares as strings, so the "median" is
45).

Add a reasoned attack and see it scored:

```bash
echo '{"pair":"rsi","hypothesis":"flat window: JS divides 0/0","input":{"closes":[5.0,5.0,5.0,5.0],"period":3},"predicted":{"diff_class":"nan-vs-num"}}' > /tmp/atk.jsonl
bin/isomorph attack examples/ta/specs/rsi.json --attacks /tmp/atk.jsonl --out /tmp/iso-demo
# {"id": "H01", "outcome": "split", "diff_class": "nan-vs-num", "right_reason": true, ...}
```
