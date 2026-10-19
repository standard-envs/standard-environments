# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `9a2717bbe990ea2fd77aec4631072f5f53f37edc` (base) and
`53b9b816ac50c7360b2ee90de141711aa199a80b` (head). What the change is meant to do:

Install runner trust from Secret Manager before VM activation.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
