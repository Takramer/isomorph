---
description: Compare two implementations of the same logic — find a divergence with a minimal repro, or emit a graded equivalence report.
argument-hint: <pathA> <pathB> [--pairs a,b] [--budget small|default|deep] | --git <repo> <revA> <revB>
---

Run the Isomorph pipeline on the two implementation roots given in
`$ARGUMENTS`. Load and follow `skills/isomorph/SKILL.md` from this plugin —
it defines the stages, the spec format, the attack format, and the verdict
semantics. The engine lives at `${CLAUDE_PLUGIN_ROOT}/bin/isomorph`; use it
for every execution, comparison and report. Do not write your own harness
or improvise a lighter-weight comparison. If the arguments are unusable
(missing paths, dirty working trees), stop and say exactly what's needed.
