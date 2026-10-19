# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `3e8fa9997e8e331d68de0cd5af45b7a031dce552` (base) and
`3c3b1d4b822e2b063fe3c57e4068cdc1d65e91bf` (head). What the change is meant to do:

Apply and verify saved Studio settings before runs.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
