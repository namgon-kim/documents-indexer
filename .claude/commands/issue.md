---
description: Resolve an issue end to end through independent review rounds and push each round to the current branch
argument-hint: <issue number or link>
---

Resolve $ARGUMENTS and commit and push it to the current branch.

Goal: meet what the issue asks for, and make it hold for every path and input the same principle applies to — not
only the case the issue shows.

Before changing code, list the paths and input variations the principle covers, and check each of them as you work.
Prefer a property or matrix test that covers the variations over one test per example.

Review rounds (the way this work converges):
1. Implement, run the tests of the touched modules and `ruff`, commit and push.
2. Have the change reviewed by a separate agent that did not write it. Give it the requirement and the diff only —
   never your conclusions, never a list of what you consider fine. Use `/code-review high` or an equivalent
   independent read.
3. Reproduce every finding before fixing it, and fix only those that reproduce. Fix the principle a finding broke,
   then look for the same principle in the places the finding did not name. Commit and push each round.
4. Repeat from 2 until a round returns no `important` finding.

Limits of the loop:
- At most 3 rounds. Past that, stop and report what remains and why, instead of continuing.
- If two rounds in a row find the same kind of problem in the same area, the principle is wrong: stop changing code
  there, say what you now think the principle is, and ask.
- A finding that needs the contract (`reports/02`) to change is not fixed in the loop: stop and ask.

Done when: the last review round found nothing important; tests of the touched modules, `ruff` and the structural
checks CI runs pass; contract text, implementation docs and tests changed together with the code; everything is
pushed; and the final message says how many rounds ran, what each found, and what was and was not verified (for
example what only CI can run).

Use what fits, without being told where: the code and impact tools in the global tool guidance (Serena for symbols,
Code Review Graph for the blast radius of a change), the skills for property-based tests, module-boundary checks,
test-strength checks and library documentation (`hypothesis`, `import-linter`, `mutmut`, `find-docs`),
`simplify` on your own diff, and past sessions (`sessions:recall`) before re-deciding something already decided.

Do not: change the meaning of a requirement or contract to make the work easier, cover a symptom instead of its
cause, decide what cannot be known, fit the code to a review comment or a passing test instead of to the
requirement, or touch changes that are not yours.

Stop and ask when: the contract has to change, requirements conflict, or the work would need a destructive or
outward-facing action beyond commit and push of this branch.
