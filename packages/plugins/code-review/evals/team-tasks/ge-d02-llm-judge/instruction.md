# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `6048d4ad611e2ef432b1a3feb7b47eb7bfa05389` (base) and
`87ff05a77d6034465622845f44f28de43d40ea43` (head). What the change is meant to do:

Nightly backup also mirrors the batch bucket's jobs/ (the run data) and skill2env/.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
