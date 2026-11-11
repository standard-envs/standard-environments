# Open Code Review reviews a change before it is merged

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The git repository at `/workspace/repo` holds the change: `afb20a054076ba43f17e3201235ecf36558d1700` (base) and
`6572000d669b45ae7e35938026fade0f2641b7b3` (head). What the change is meant to do:

Field help on the Studio load form and the sampling fields.

Step 1 is the grouping agent: it answers the grouping request Open Code Review sends its model.
Steps 2 to 9 are the reviewers, one per group. The change has 8 reviewable files, so it can
have at most 8 groups; a reviewer step past the last group starts no agent. Step 10 writes the
report. Each agent is started with the message the `open-code-review-orchestrator` skill sends
it. The report is graded against the change's known issues.
