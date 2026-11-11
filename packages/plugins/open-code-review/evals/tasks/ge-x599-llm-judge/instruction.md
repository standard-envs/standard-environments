# Open Code Review reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `703916aaf960722c29296651c00c02133dc458d4` (base) and
`1839e614326e5c59ba7cf2357487d1f98f4bc159` (head). What the change is meant to do:

Enable automatic runner preparation in launch readiness and rollout.

Step 1 is the grouping agent: it answers the grouping request Open Code Review sends its model.
Steps 2 to 56 are the reviewers, one per group. The change has 55 reviewable files, so it can
have at most 55 groups; a reviewer step past the last group starts no agent. Step 57 writes the
report. Each agent is started with the message the `open-code-review-orchestrator` skill sends
it. The report is graded against the change's known issues.
