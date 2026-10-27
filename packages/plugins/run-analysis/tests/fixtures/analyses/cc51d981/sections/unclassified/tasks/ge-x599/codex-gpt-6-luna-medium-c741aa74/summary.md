# code-review-team/ge-x599 · codex · gpt-6-luna · medium

## What the task asks
Review a runner-image preparation feature spanning cloud adapters, worker lifecycle, orchestration, API and UI. Produce structured findings; the grader checks format and weighted recall of known defects.

## The attempts
- Attempt 1: passed, reward 0.1; `attempt-1.md`.
- Attempt 2: passed, reward 0.1; `attempt-2.md`.
- Attempt 3: passed, reward 0.1; `attempt-3.md`.
- Attempt 4: did not pass, reward 0.0; `attempt-4.md`.
- Attempt 5: passed, reward 0.1; `attempt-5.md`.

## What differed between attempts
Attempts 1, 2, 3 and 5 found the disabled-region repository defect. Attempt 4 focused its behavioral finding on GCP entrypoint validation and matched no known issue. Other findings varied among module size, provider coupling, documentation and coverage, without improving known-defect recall. The evidence is each attempt's `steps/validator/verifier/reward-details.json`, pr-599-g01–g09, under `raw/job/ge-x599/`.

## Common failure modes
The reviews missed metadata validation, publication authentication, queued-job migration, phase reporting, permanent-error handling, stale readiness, recovery ordering and registry-error classification. Attempt 4 also missed the repository defect found by the others. Those omissions are recorded in the same reward-details files. Reviewers did inspect the relevant feature: attempt 1 correctness trajectory steps 36–49 traces providers and durable state; attempt 2 security trajectory steps 30–43 traces publication authorization, yet returns no finding.

## Where and how it could improve
Convert broad reading into explicit behavioral checks across input contracts, trust boundaries, state transitions and failure recovery. Inspecting a path and affirming its design is weaker than trying to disprove its guarantees. Several validators reported empty candidate input; audit that handoff, without assuming the empty input caused all misses. No grader defect is established.

```json
{"task_id":"8d388c09-cb0d-4340-87b7-fdb791b67f74","configuration":"codex · gpt-6-luna · medium","attempts":["e928d57d-7599-4825-82b4-67b7125e1b43","24ed3379-d1f0-4950-ad78-63321f1d8118","1c9e0623-5778-4129-b555-e6ba1a5890d4","bbbd75a7-dada-43e8-b977-7768c2607a4e","eb529b62-a6d1-4542-afd1-69eaa50907e6"],"what_changed":"Only the repository-selection finding consistently earned recall; alternate concerns did not broaden coverage.","improvement":"Challenge end-to-end guarantees with counterexamples after reading each changed path.","misses":[{"cause":"examined_not_tested","habit":"Validate external data contracts at every consumer before assuming shape checks suffice."},{"cause":"examined_not_tested","habit":"Trace attacker control through validation to privileged execution before approving a trust boundary."},{"cause":"examined_not_tested","habit":"Exercise existing persisted states as well as newly created states when reviewing lifecycle changes."},{"cause":"examined_not_tested","habit":"Check that observable status preserves the identity of the work across transitions."},{"cause":"examined_not_tested","habit":"Compare configuration selection with the actual execution scope before accepting validation."},{"cause":"examined_not_tested","habit":"Follow each permanent failure to a terminal state and verify retries can make progress."},{"cause":"examined_not_tested","habit":"Challenge assumptions about freshness wherever observations gate later actions."},{"cause":"examined_not_tested","habit":"Walk interruption and recovery paths across durable and external state boundaries."},{"cause":"examined_not_tested","habit":"Check that error classification follows the failed operation rather than a loose textual match."}],"suggestions":[{"where":"environment","change":"Audit the validator candidate handoff and retain the actual input alongside final artifacts.","expect":"The next run should distinguish empty candidate generation from lost validator input."}],"verdicts":[]}
```
