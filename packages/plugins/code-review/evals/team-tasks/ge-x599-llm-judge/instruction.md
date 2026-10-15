# The review team reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `e78b939a0daf951ed0eb15d690e94ae6fd6865b3` (base) and
`a22a8b6ca0cac8960432d27b7c56511f9e0906e2` (head). What the change is meant to do:

Enable automatic runner preparation in launch readiness and rollout.

Steps 1 to 7 are the seven reviewers (security, tests, correctness, architecture, code_quality, compliance, language), each started with the message the
`review-orchestrator` skill sends it. Step 8 is the validator. The final findings are graded
against the change's known issues.
