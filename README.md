# Isomorph

**Check whether two codebases do the same thing, or get the exact input where they don't.**

Isomorph takes two versions of the same logic (a Python original and its JavaScript port, say) and tries hard to make them disagree. Each function pair ends with one of three verdicts: `DIVERGENCE`, `NO DIVERGENCE FOUND`, or `UNVERIFIABLE`. It never says "equivalent".

**Who it is for:** anyone shipping a port, a rewrite, or the same rule written twice (mobile and backend, say), who wants an outside check that the two behave alike.

**What it is:** a Claude Code plugin, not a program. The repo holds no runtime code. It holds one skill (`skills/isomorph/SKILL.md`), the written instructions Claude follows, and one slash command (`/isomorph`) that starts it. Claude runs the pipeline in your own session and writes the test harnesses for each comparison as it goes.

**Status:** v0. It has not yet passed its own blind benchmark ([docs/PLAN.md](docs/PLAN.md)). Do not trust a `NO DIVERGENCE FOUND` from v0 for anything with money on it. A `DIVERGENCE` comes with a repro you can run yourself.

## Try it

Needs Claude Code with the most capable model you have, Python 3.10+, Node 20+ and Git. macOS or Linux.

```bash
git clone https://github.com/Takramer/isomorph.git
claude --plugin-dir ./isomorph        # loads the plugin for this session
```

Then, inside the session:

```
/isomorph path/to/implA path/to/implB
```

`--pairs a,b` limits the run to named function pairs; `--budget small|default|deep` sets how long the search runs. Both paths must be clean git trees: Isomorph compares commits, not unsaved edits.

To keep it in one project instead, copy the skill:

```bash
cp -r isomorph/skills/isomorph your-project/.claude/skills/isomorph
```

More in [docs/INSTALL.md](docs/INSTALL.md) and [docs/USAGE.md](docs/USAGE.md).

## What you get back

Everything lands in `./isomorph-report/`: the function pairing it used, a contract per pair, the harnesses, the repros and a report. Two example verdicts, written to show the format (not from a real run):

> **DIVERGENCE** — `computeRSI` disagrees when the input has a gap of missing values as long as the period. Python returns 50.0; JS returns NaN, which spreads to every later value. Minimal repro: a 15-element array.

> **NO DIVERGENCE FOUND** — some properties proven by trying every small input, others survived a large adversarial search, and the I/O layer marked `UNVERIFIABLE`, with the reason.

Every claim must trace to a logged run, an enumeration, or a quoted source line. What it could not check, it says it could not check.

## How it works

```mermaid
flowchart TD
  A[1. Ingest: pair functions by role, not name] --> G{You confirm the pairing}
  G --> B[2. Contracts: edge cases, number handling, errors]
  B --> C[3. Properties: what 'equal' means per pair]
  C --> D[4. Harness: a sandboxed runner per pair]
  D --> E[5. Adversarial search: fuzzing plus reasoned attacks]
  E --> F[6. Triage: shrink each divergence to a minimal repro]
  F --> R[7. Report: divergences, proven properties, what stayed unverifiable]
```

1. **Ingest.** Read both trees and pair comparable functions by what they do. You confirm the pairing; this is the one step that needs a person.
2. **Contracts.** Write down each side's input domain, edge cases and number handling. A mismatch here is a finding before any code runs.
3. **Properties.** Decide, in writing, what "equal" means per pair: exact, within a float tolerance, order-insensitive.
4. **Harness.** Generate a small runner per pair: no network, scratch folder, timeouts.
5. **Adversarial search.** Random and coverage-guided inputs, plus attacks the model builds by reading where the two sides differ, each with a stated guess of what will break. The reasoned attacks are the point.
6. **Triage.** Shrink each divergence to the smallest input that still shows it, trace it to a line on each side, grade how bad it is.
7. **Report.** One file with the repros, the proven properties, and the list of what could not be checked.

Full detail in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Why

AI made rewrites cheap. Ports and service splits often ship on tests that both authors wrote, so both authors' blind spots sit inside the safety net. Isomorph is a third party whose only job is to ask whether the two actually behave the same.

## Scope (v1)

- **Deterministic logic only:** parsers, calculators, validators, encoders, indicator math, pricing and tax rules. Concurrency, network services and UI get `UNVERIFIABLE`, not a guess.
- **Languages:** Python and JavaScript/TypeScript first.
- **Local runs:** the harnesses run on your machine with no network access. Claude reads your code the same way it reads any file in a session.

## Repo layout

| Path | What it holds |
|---|---|
| `skills/isomorph/SKILL.md` | The pipeline: stages, file formats, sandbox rules, verdicts |
| `commands/isomorph.md` | The `/isomorph` slash command |
| `.claude-plugin/plugin.json` | Plugin manifest |
| `docs/` | Install, usage, architecture, and the build plan with its pass/fail gates |
| `eval/` | Placeholder for the planted-bug benchmark; empty for now |
| `CLAUDE.md` | Rules for agents working in this repo |

## License

MIT. See [LICENSE](LICENSE).
