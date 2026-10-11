# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `2b4763fcc67bbe02529cd0f25be1814554170892` (base) and
`2904bd44a26c612ed673d8a612bf3dd7ab70d213` (head). What the change is meant to do:

Field help on the Studio load form and the sampling fields.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
