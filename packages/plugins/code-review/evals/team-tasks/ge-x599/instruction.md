# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `703916aaf960722c29296651c00c02133dc458d4` (base) and
`1839e614326e5c59ba7cf2357487d1f98f4bc159` (head). What the change is meant to do:

Enable automatic runner preparation in launch readiness and rollout.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
