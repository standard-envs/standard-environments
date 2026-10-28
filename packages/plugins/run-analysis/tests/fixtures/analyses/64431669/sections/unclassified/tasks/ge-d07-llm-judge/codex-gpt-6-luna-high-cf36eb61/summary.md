# code-review-team/ge-d07-llm-judge · codex · gpt-6-luna · high

## What the task asks
Review a web UI change against the supplied base ref through specialist reviewers and a validator, delivering structured findings. The judge evaluates known-issue coverage, validity of other findings, severity and fixes, and engineering value; format is also checked (facts/ge-d07-llm-judge/codex-gpt-6-luna-high-cf36eb61.json, verifier_rewards; raw/job/ge-d07-llm-judge/b52ebb9d/sha256-877351a28a67464d9df02ae4c__sJUNaGv/steps/validator/verifier/reward-details.json, review.criteria).

## The attempts
- Attempt 1: passed, review score 0.3375; draft-attempt-1.md.
- Attempt 2: passed, review score 0.3375; draft-attempt-2.md.
- Attempt 3: passed, review score 0.3375; draft-attempt-3.md.
- Attempt 4: passed, review score 0.5875; draft-attempt-4.md.
- Attempt 5: passed, review score 0.4125; draft-attempt-5.md.

## What differed between attempts
The earlier reviews found minor help-text or convention concerns without known interaction defects. Attempt 4 identified the hover gap, and attempt 5 identified retained focus after toggling closed. Attempt 4 also had stronger validity and severity judgments than attempt 5, explaining its higher composite score despite similar known-issue coverage (each attempt's reward-details.json, review.criteria).

## Common failure modes
Every review missed hovered Escape and registry-grid alignment. The early reviews substituted visibility-test gaps for existing behavioral defects. Inflated convention severities and vague or missing fixes recurred (each attempt's reward-details.json, known_issues and severity_and_fixes reasoning). Attempt 3 additionally relied on an unconfirmed run-condition premise (its finding_validity reasoning).

## Where and how it could improve
Verify rendered interaction transitions and supported data variation after reading source. Establish concrete current harm before assigning severity, verify behavioral premises across callers, and make fixes specific enough to apply. No task or grader modification is supported; the judge's broader scoring transparently credits useful non-known findings while still identifying missed behavior.

```json
{"task_id":"e1cdbde7-7077-4774-abd8-bee5aa408536","configuration":"codex · gpt-6-luna · high","attempts":["b52ebb9d-3d54-4a69-998e-de53969580ab","75e79792-0014-412a-afa0-b86757dc3089","497d1e34-af65-4576-8127-be78b8ef5edb","5061fe96-92e9-42fe-8e9c-a08299415353","3d401670-876c-4d31-964b-6c14130df9e5"],"what_changed":"Later attempts found concrete interaction defects, with attempt 4 also improving validity and severity calibration.","improvement":"Verify behavioral transitions, ground severity in current harm and provide concrete remediation.","misses":[{"cause":"examined_not_tested","habit":"Exercise continuous pointer movement through the full interactive region."},{"cause":"examined_not_tested","habit":"Verify each dismissal action from every supported opening state."},{"cause":"examined_not_tested","habit":"Compare rendered visibility with semantic state after complete interaction sequences."},{"cause":"examined_not_tested","habit":"Check layout assumptions against supported data variation and wrapping."},{"cause":"examined_not_tested","habit":"Trace each behavioral premise through callers before reporting a defect."},{"cause":"unknown","habit":""},{"cause":"unknown","habit":""}],"suggestions":[],"verdicts":[]}
```
