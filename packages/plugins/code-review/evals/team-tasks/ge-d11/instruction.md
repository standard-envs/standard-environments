# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `a838079fa9305baeb4455b7615a4354b6a6cbad7` (base) and
`88f8f200a842e19a02436e34764a8e9798f024cf` (head). What the change is meant to do:

Nightly backups stay local: verified dump on the operator's Mac plus a CAS copy; remove the unused cloud dump path.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
