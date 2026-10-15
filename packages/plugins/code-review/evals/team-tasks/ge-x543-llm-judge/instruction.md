# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `ee540f7550743b5be43544568cf11f47d82c849f` (base) and
`a4f327bc9cd00e40b34a75c524d6ab13b65790d2` (head). What the change is meant to do:

Stream production logs into logs/prod-*, with a prune.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
