# Isomorph

**Check whether two codebases do the same thing, or get the exact input where they don't.**

Isomorph takes two versions of the same logic (a Python original and its JavaScript port, two commits of a refactor, two teams' takes on one spec) and tries hard to make them disagree. Each function pair ends with one of three verdicts: `DIVERGENCE`, `NO DIVERGENCE FOUND`, or `UNVERIFIABLE`. It never says "equivalent".

**Who it is for:** anyone shipping a port, a rewrite, or the same rule written twice (mobile and backend, say), who wants an outside check that the two behave alike.

**What it is:** a Claude Code plugin with a bundled engine.

- **Claude** reads both codebases, pairs functions by what they do, writes down what "equal" means, and builds attacks aimed at the places the two differ.
- **The engine** (`bin/isomorph`) runs both sides in sandboxed workers, searches, shrinks every divergence to a minimal input, re-checks it in fresh processes, and writes every piece of evidence. It is plain Python and Node with nothing to install.

Claude never writes an outcome into the evidence. Every result in the report was produced by the engine and can be re-run.

**Status:** v0.2. The engine is built and tested. On the planted-bug benchmark ([eval/](eval/README.md)) the engine alone, with no model, finds 19 of 20 bugs with zero false alarms. On the blind benchmark against a real audited Python→JS port ([docs/PLAN.md](docs/PLAN.md), Gate 1), it rediscovered 5 of the 6 cross-implementation drifts the hand audit found, plus one the audit missed. It cannot see bugs both implementations share; that needs a reference oracle. Do not trust a `NO DIVERGENCE FOUND` for anything with money on it yet. A `DIVERGENCE` comes with a repro you can run yourself.

## See it work in 5 seconds

Needs Python 3.10+, Node 20+, Git. macOS or Linux.

```bash
git clone https://github.com/Takramer/isomorph.git && cd isomorph
bin/isomorph run examples/ta/specs/*.json --seed demo --out /tmp/iso-demo
```

```
  median                       DIVERGENCE  (2 root causes)
  rsi                          DIVERGENCE  (1 root cause)
```

That example is a small indicator library and its JS port. The engine found all three bugs the port ships with and shrank each one:

> **rsi · `nan-vs-num`** — input `{"closes": [1.0, 1.0], "period": 1}`. Python returns `[null, 100.0]`, JS returns `[null, NaN]`. Splits at two equal closes, agrees one ULP either side; every divergent case had a repeated value. A flat window makes the port divide 0 by 0.

> **median · `value`** — input `[0, 45, 5]`. Python says 5, JS says 45: the port's `sort()` compares numbers as strings.

> **median · `err-vs-val`** — input `[]`. Python raises, JS returns `undefined`.

## Use it from Claude Code

Install it from inside Claude Code:

```
/plugin install isomorph --marketplace Takramer/isomorph
```

Then run it:

```
/isomorph path/to/implA path/to/implB
/isomorph --git path/to/repo <before-commit> <after-commit>      # refactor check
```

`--pairs a,b` limits the run to named function pairs; `--budget small|default|deep` sets how hard it searches. Both paths must be clean git trees: Isomorph compares commits, not unsaved edits.

More in [docs/INSTALL.md](docs/INSTALL.md) and [docs/USAGE.md](docs/USAGE.md).

## What you get back

Everything lands in `./isomorph-report/`. For each divergence:

- the **minimal input** and what each side did with it
- a **repro file** that re-runs it in fresh processes (`bin/isomorph repro <file>`)
- the **observed boundary**: the exact values where the two sides go from agreeing to splitting
- the **input features** of the divergent region (for example "every divergent case had a NaN")
- which search strategy found it: edge cases, random, mutation, exhaustive enumeration, or Claude's reasoned attacks
- Claude's root cause (a line on each side), severity and blast radius, labelled as model-asserted, with every cited line checked to exist

For a pair with no divergence: the domains **proven** by trying every input, how many inputs and attacks it **survived**, and how much room the float tolerance leaves for a real bug to hide in.

`bin/isomorph audit` recomputes every claim in the report from the logs and replays every repro.

## Turn findings into protection

- **Regression tests:** `bin/isomorph emit-tests --dest tests/isomorph` writes each divergence as a pytest file and a `node:test` file. They stay skipped until you say which side is right (`--truth a` or `--truth b`).
- **Drift alarm for CI:** `bin/isomorph baseline --write isomorph-baseline.json`, then `bin/isomorph drift --baseline isomorph-baseline.json --replay` on every run. It fails on a new divergence or weaker evidence.

## How it works

```mermaid
flowchart TD
  A[1. Align: pair functions by role, not name] --> G{You confirm the pairing}
  G --> B[2. Contracts: edge cases, number handling, errors]
  B --> C[3. Spec: input domain, adapters, what 'equal' means]
  C --> P[Probe: does each side agree with itself?]
  P --> D[4. Search: enumerate small domains, edge cases, random, mutation]
  D --> E[5. Reasoned attacks: Claude's hypotheses, executed by the engine]
  E --> F[6. Triage: shrink, recheck in fresh processes, map the boundary]
  F --> R[7. Report + audit]
```

Steps 1–3 and 5's hypotheses are Claude's reasoning. Everything that runs code is the engine. Full detail in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Honesty rules the engine enforces

- A divergence counts only if it reproduces in fresh processes every time.
- Timeouts and crashes are never counted as divergence.
- A side that gives different answers for the same input makes the pair `UNVERIFIABLE`.
- If nearly every input errors on both sides, agreement is called vacuous.
- "Proven" only ever means "every input in this finite domain was run."
- Same seed, same findings: on any machine, on any supported Python.

## Scope

- **Deterministic logic:** parsers, calculators, validators, encoders, indicator math, pricing and tax rules, and classes driven by method calls. Concurrency, network services and UI get `UNVERIFIABLE`, not a guess.
- **Languages:** Python, JavaScript, and TypeScript (run directly on Node 22.6+; `.tsx` must be built first).
- **Local only:** your code never leaves your machine. Workers run in a scratch folder. Network access is cut off by the kernel on Linux where it allows, and only stubbed elsewhere, so [compare code you do not trust in a container](docs/INSTALL.md#sandboxing-read-this).

## Repo layout

| Path | What it holds |
|---|---|
| `skills/isomorph/SKILL.md` | The pipeline Claude follows |
| `commands/isomorph.md` | The `/isomorph` slash command |
| `isomorph/` | The engine (stdlib Python + a Node worker) |
| `bin/isomorph` | Engine launcher |
| `examples/ta/` | A Python module and its buggy JS port, with specs |
| `eval/` | Planted-bug benchmark that scores the engine (Gate 2) |
| `tests/` | Engine tests |
| `docs/` | Install, usage, architecture, and the build plan with its pass/fail gates |

## License

MIT. See [LICENSE](LICENSE).
