---
description: Resolve an issue end to end and push it to the current branch (goal, done criteria, limits only)
argument-hint: <issue number or link>
---

Resolve $ARGUMENTS and commit and push it to the current branch.

Goal: meet what the issue asks for, and make it hold for every path and input the same principle applies to — not
only the case the issue shows.

Done when:
- the tests of the touched modules and `ruff` pass, and the checks CI runs on structure pass;
- you reviewed the whole diff of your own work (`/code-review high`) and fixed what it found;
- contract text, implementation docs and tests changed together with the code;
- everything is committed and pushed, and the final message says what was and was not verified.

Use what fits, without being told where: the code and impact tools in the global tool guidance (Serena for symbols,
Code Review Graph for the blast radius of a change), the skills for property-based tests, module-boundary checks,
test-strength checks and library documentation (`hypothesis`, `import-linter`, `mutmut`, `find-docs`),
`simplify` on your own diff, and past sessions (`sessions:recall`) before re-deciding something already decided.

Do not: change the meaning of a requirement or contract to make the work easier, cover a symptom instead of its
cause, decide what cannot be known, or touch changes that are not yours.

Stop and ask when: the contract (`reports/02`) has to change, requirements conflict, or the work would need a
destructive or outward-facing action beyond commit and push of this branch.
