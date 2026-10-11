# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `6cf396406a75c11ef39706f17251560f59a22d97` (base) and
`0fd38dbe75f82b811becba27087bb1147bdf44f2` (head). What the change is meant to do:

Install runner trust from Secret Manager before VM activation.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
