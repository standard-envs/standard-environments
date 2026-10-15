# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `4cd0e2b20c50ace862ffbdb136a34ea3884b2351` (base) and
`28b92195fa6bf11d24cbc755095e9b66fbf16f35` (head). What the change is meant to do:

Apply and verify saved Studio settings before runs.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
