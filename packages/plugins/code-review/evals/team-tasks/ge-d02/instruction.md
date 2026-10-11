# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `b165d45e088ac6bd4ac9d7bcd763bf1c0b561e0f` (base) and
`974133a8a44b5068b9d288e08b3eabec1c3a5e25` (head). What the change is meant to do:

Nightly backup also mirrors the batch bucket's jobs/ (the run data) and skill2env/.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
