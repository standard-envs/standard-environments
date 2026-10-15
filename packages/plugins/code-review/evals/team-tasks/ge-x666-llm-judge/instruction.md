# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `ef0200d77d2ad6c5406fe676be9f108ae41d7c69` (base) and
`03eef067559452df5743deb6dfb88e2851208387` (head). What the change is meant to do:

Local Docker lane pins build contexts and service images to frozen digests.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
