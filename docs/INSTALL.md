# Install & Setup

Isomorph ships as a **Claude Code plugin** with a bundled engine. The model
in your session does the reading and reasoning; the engine (`bin/isomorph`,
stdlib-only Python plus a Node worker, nothing to `pip` or `npm install`)
does every execution. There is no server, no account, no telemetry.

## Requirements

- **Claude Code** ≥ 2.x, with a frontier-class model selected. The
  adversarial-search stage depends on deep cross-codebase reasoning —
  smaller models will produce shallow attacks and untrustworthy
  NO-DIVERGENCE verdicts. If in doubt, run `/model` and pick the most
  capable model available to you.
- **Runtimes for the code under test.** For the v1 language pair:
  - Python ≥ 3.10 on `PATH` (`python3 --version`)
  - Node.js ≥ 20 on `PATH` (`node --version`)
- **Git** (used for pinning target commits and scratch worktrees).
- macOS or Linux. Windows untested.

## Install

### Option A — install the plugin (recommended)

Inside Claude Code:

```
/plugin install isomorph --marketplace Takramer/isomorph
```

On a version before 2.1.275, use two commands, one at a time:

```
/plugin marketplace add Takramer/isomorph
```

```
/plugin install isomorph@isomorph
```

To try it for one session without installing, clone the repo and run
`claude --plugin-dir ./isomorph`.

### Option B — vendor into one project

The skill needs the engine beside it, so copy the whole plugin folder
rather than just the skill:

```bash
cp -r isomorph your-project/.claude/isomorph
claude --plugin-dir your-project/.claude/isomorph
```

### Check the install

From a clone of the repo:

```bash
bin/isomorph doctor     # runtimes + sandbox level (network namespace or stubs)
bin/isomorph selftest   # codec round-trip through real Python and Node workers
```

## Setup per comparison

1. **Pin your targets.** Isomorph compares *commits*, not working trees.
   Check out (or worktree) the exact revision of each implementation:

   ```bash
   git -C implA worktree add /tmp/isomorph/A <commitA>
   git -C implB worktree add /tmp/isomorph/B <commitB>
   ```

   Dirty working trees are refused by default — a finding against code that
   changes underneath you is worthless.

2. **Run:**

   ```bash
   /isomorph /tmp/isomorph/A /tmp/isomorph/B
   ```

3. **Confirm the alignment map** when prompted (stage 1 output). This is the
   one required human step: Isomorph pairs functions by semantic role and
   shows you the map with per-pair confidence; correct anything it got wrong
   before the search stages run.

4. **Read the report** at `isomorph-report/REPORT.md` (plus `report.json`
   for machines). Every divergence includes a runnable minimal repro under
   `isomorph-report/repros/` — verify them yourself; don't take the prose
   on faith.

## Sandboxing (read this)

Isomorph **executes the code under test** once the spec is written. The
engine's workers run with these constraints; `doctor` tells you which
network level you got:

- working directory is a scratch dir, never the repo; `HOME` and `TMPDIR`
  point there; the environment is scrubbed (`TZ=UTC`, `LC_ALL=C`,
  `PYTHONHASHSEED=0`) and no `__pycache__` is written into your tree
- network: an empty network namespace (`unshare -rn`) on Linux when
  available; otherwise socket/`fetch` stubs only
- per-input timeout (default 5s), memory and file-size limits; a hung
  worker is killed and replaced
- target code is imported/required, never shelled into with
  user-controlled strings
- nothing executes during alignment and contract writing

If you are comparing code you do not trust at all, run the whole session in
a container or VM. Isomorph's sandbox is a seatbelt, not a prison.

## Uninstall

```bash
claude plugin uninstall isomorph
```

Reports live in `isomorph-report/` in your cwd; delete them whenever.

## Troubleshooting

- **`/isomorph` not found** — restart the Claude Code session after install;
  check `claude plugin list`.
- **"dirty working tree" refusal** — commit, stash, or use a pinned
  worktree as shown above.
- **Python/Node mismatch findings** — the report tags divergences it
  attributes to *runtime version* semantics separately from logic drift;
  make sure the runtimes match what each side ships with in production.
- **Runs are slow** — the engine typically runs 1,000–3,000 case pairs per
  second for small pure functions; slow targets dominate. Narrow the
  alignment map to the pairs you care about, or use `--budget small` first.
- **"probe failed" / UNVERIFIABLE** — a side gave different answers for the
  same input (randomness, time, module-level state). Make the adapter pin
  that state, or accept the honest UNVERIFIABLE.
