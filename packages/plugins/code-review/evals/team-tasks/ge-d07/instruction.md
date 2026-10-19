# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `afb20a054076ba43f17e3201235ecf36558d1700` (base) and
`6572000d669b45ae7e35938026fade0f2641b7b3` (head). What the change is meant to do:

Field help on the Studio load form and the sampling fields.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
