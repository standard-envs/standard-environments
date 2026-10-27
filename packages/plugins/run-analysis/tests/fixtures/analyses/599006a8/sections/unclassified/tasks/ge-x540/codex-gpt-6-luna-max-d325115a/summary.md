# code-review-team/ge-x540 · codex · gpt-6-luna · max

## What the task asks
Review a change intended to navigate incomplete benchmark rounds. Specialist reviewers inspect the code and produce structured findings, followed by validation. The grader measures recall of known defects and output formatting, without independently establishing precision for every additional finding.

## The attempts
- Attempt 1: passed, 0.3333; draft-attempt-1.md.
- Attempt 2: passed, 1.0; draft-attempt-2.md.
- Attempt 3: passed, 0.6667; draft-attempt-3.md.
- Attempt 4: passed, 1.0; draft-attempt-4.md.
- Attempt 5: passed, 1.0; draft-attempt-5.md.

## What differed between attempts
Each review found completed-list truncation. The first missed row identity and stale selection state; the third found row identity but missed stale state. The other attempts covered every known issue (each attempt's steps/validator/verifier/reward-details.json, criterion reasoning, cited in its report). Successful reviewers explicitly reasoned about refetches changing the available collection, whereas the weaker reviews mainly traced current request/response propagation.

## Common failure modes
The first and third reviews omitted changing-state recovery despite inspecting the UI (their correctness trajectories, steps 28 and 34 respectively). Separate specialist findings sometimes repeated the same root cause in otherwise successful reviews (attempts 2 and 4, grader pr-540-g03 reasoning).

## Where and how it could improve
Use behavioral examples while tracing inspected code, then consolidate final findings by root cause. The repeated miss supports a general habit of considering how saved UI state remains valid when underlying data changes; it does not justify disclosing the benchmark's specific triggering input. The files show no need for a grader or environment change.

```json
{"task_id":"97276270-8a28-4afe-960e-cd7ebaa34b95","configuration":"codex · gpt-6-luna · max","attempts":["1af6a888-bacb-4b72-9d1d-62cfc7942f29","371897ad-9762-4c8a-bc07-10bea7022eca","04a76fc6-4678-4c69-bfcd-0c05bfee9596","179cac0c-06dd-4545-a480-1186cee48188","a8e882c0-62b1-4c3e-989f-2e6fc7f7066e"],"what_changed":"Coverage varied with whether reviewers followed identity and changing state behavior beyond request propagation.","improvement":"Exercise behavioral examples for inspected code and consolidate findings by distinct root cause.","misses":[{"cause":"examined_not_tested","habit":"Use concrete behavioral examples to verify assumptions in each inspected layer before finalizing the review."},{"cause":"examined_not_tested","habit":"Trace user interactions across changing data and verify that saved state still allows the workflow to continue."}],"suggestions":[],"verdicts":[]}
```
