# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `69eecea55051ec7ee735847eabadc77def7ba393` (base) and
`b797958a7b7c3ecf82c937ec8578b2bd6447a94c` (head). What the change is meant to do:

Local Docker lane pins build contexts and service images to frozen digests.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
