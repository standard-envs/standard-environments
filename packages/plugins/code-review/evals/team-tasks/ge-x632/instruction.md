# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `c38967d1ca7f79591e98f000dc4b0b6e60170d3c` (base) and
`912bbde3f8eb00711c957e8bcb27e37b71194a35` (head). What the change is meant to do:

Authenticate runner image publications against external trust.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
