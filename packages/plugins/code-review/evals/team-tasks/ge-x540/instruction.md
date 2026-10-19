# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `5f921b08cfdaef2d93b46f86e6c7e13540cc9b64` (base) and
`034e4f9a7130c4db13cdbfe2faf88dceac5d613d` (head). What the change is meant to do:

Navigate incomplete rounds.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
