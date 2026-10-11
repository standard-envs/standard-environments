# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `7197e4ad4f2bd36c3bbb8bd716f5a1d68f2ad453` (base) and
`1dc38ef2fafd17ed87481192c5cb752eb044a020` (head). What the change is meant to do:

Authenticate runner image publications against external trust.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
