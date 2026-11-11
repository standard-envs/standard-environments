# Open Code Review reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `9a2717bbe990ea2fd77aec4631072f5f53f37edc` (base) and
`53b9b816ac50c7360b2ee90de141711aa199a80b` (head). What the change is meant to do:

Install runner trust from Secret Manager before VM activation.

Step 1 is the grouping agent: it answers the grouping request Open Code Review sends its model.
Steps 2 to 7 are the reviewers, one per group. The change has 6 reviewable files, so it can
have at most 6 groups; a reviewer step past the last group starts no agent. Step 8 writes the
report. Each agent is started with the message the `open-code-review-orchestrator` skill sends
it. The report is graded against the change's known issues.
