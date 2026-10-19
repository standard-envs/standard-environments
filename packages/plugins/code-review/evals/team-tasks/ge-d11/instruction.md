# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `b402b544597eccac65a7dae53b2120a3daf31fca` (base) and
`9156b49d0af255b09390fbe6f9fb3fd1ee87cb6b` (head). What the change is meant to do:

Nightly backups stay local: verified dump on the operator's Mac plus a CAS copy; remove the unused cloud dump path.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
