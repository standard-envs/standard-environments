# Live acceptance, October 15, 2026

The local acceptance stack uses an isolated Postgres database, API, web app and
Temporal worker. It launches a separate Cloud Run job with the production plugin
image build path. The shared application database and existing plugin job were
not modified. A temporary capability-only callback proxy connects that cloud job
to the local broker; this does not establish production deployment readiness.

## Verified

- A browser question with no selected evidence completed through real Codex
  inference. The original composer and API rejected that question; both now
  accept an empty scope. The regression tests failed before the fix and passed
  afterward: 25 conversation API tests and 11 conversation UI tests.
- Session `cf28c899-b3db-4624-b700-63733ba145ea` retained a native trace with
  22 records and an ATIF trace with seven steps. Both downloaded through the
  authorized artifact API, and the ATIF passed Harbor's trajectory model.
- Refinement `e394637a-0201-43dc-b9ca-111850b42edd` generated a valid candidate
  through execution `ge-plugin-acceptance-947-jjj25`. The browser displayed its
  six-line SKILL.md addition and opened its cited historical report with a digest.
- The candidate distinguishes the human requirement from observed failures. It
  does not claim the historical report established answer leakage or that the
  candidate improved quality. It records the missing historical skill bundle.

The input report is an isolated copy of retained analysis
`8e063a7f-b10b-4996-a3e5-9366ef2c1cef`; its report and analyst artifacts retain their
original CAS identities. Source trial rows were not imported. No scores, reports
or candidate outputs were fabricated.

The image was built from `12ed282fc5a8911cad980140d305ad3a616b891b`:
`us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/plugin-run@sha256:b7283445654eddc301a1f4f41350edaa04662f54479f99d43b536638551a2bce`.
The open-question fix runs in the local API and web source; it does not change
that plugin image.

## Evaluation boundary

The existing analysis task `ra-2e58999a` from the separate evaluation worktree
at `abb2f6865` failed launch admission because its build allowlist repeats
`github.com`. No evaluation arm started from that attempt. A temporary acceptance
copy removes that duplicate and moves recorded inputs from the replaceable skill
folder to `/opt/analysis-eval/inputs`. The task instruction, Dockerfile and collection
argument use that stable path; the grading code and rubric remain unchanged.
Harbor empties injected skill folders, so the original layout cannot support this
comparison. The separate evaluation generator still needs the same path change.

Refinement `58112d33-42b1-42f6-bf2a-ef0ae461153e` launched paired groups
`c742d4ae-77d8-482b-ad5a-a78fcfe3e35d` and
`81907009-bc52-4f98-ad4d-17a59d5acf54` with the corrected task. Both use Codex
GPT-6-Luna and the same Codex GPT-6-Luna evaluator. Private activation was refused
while the earlier comparison was incomplete. Both arms completed with one scored trial, zero void trials and zero unscored
trials. The browser showed baseline reward 0.7147 and candidate reward 0.2301;
the candidate received a -0.5 hazards component. One case does not establish
quality improvement, and this result does not support adopting the candidate.

The browser then activated the candidate privately in the isolated database and
rolled it back, with both transitions and review feedback visible. The final
state is `rolled_back`. Production activation was not performed.

The source layout compatibility patch remains outside the separate evaluation
worktree, which was not modified. Its generator still needs that correction
before unmodified generated tasks can be used for this comparison.
