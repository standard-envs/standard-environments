# Hosted acceptance, October 15, 2026

The hosted flow has completed open chat, a real Run Analysis report, skill
refinement, six scored evaluation trials, temporary private activation, candidate
execution and rollback followed by a fresh execution of the shipped skill.
Report citation navigation was verified after PR #989 deployed on October 16 UTC.

The browser used `https://dev.general-environments.ai`, the shared Cloud SQL
application database, Cloud Run plugin execution and GCP Batch evaluations.
The generated evaluation tasks were imported through the application from
`packages/plugins/run-analysis/se.toml`; no temporary task copies or callback
proxy were used for this flow.

## Shipped inputs and candidate

- Task QA session `febbc6cd-af61-4cb0-987b-e7df6b367289` answered an open question
  without evidence and then read selected real run/report evidence. Native and
  Harbor-valid ATIF traces were retained. After idle worker replacement, one
  request failed with HTTP 502; reload and retry completed with prior context.
  A later idle-resume check on the deployed release completed without reload
  or retry: turn `b8715c70-3e86-434d-aaf4-13339f612b12` resumed the same native
  thread in generation 3, cited the selected report and validator evidence,
  and returned the browser to ready. Its refreshed native trace has 105 records;
  its Harbor-valid ATIF has 23 steps. The earlier failed attempt remains part
  of the record.
- Run Analysis `d930ac11-5220-4dd4-8bad-e5658e3d7fd6` completed on 45 real
  executions across nine tasks. Its report manifest is
  `sha256:4b68817a1910154582631be889d5c9ad7c32952ef46a00aed2b9f02f8191b21c`.
  The browser rendered the report; three native traces and three Harbor-valid
  ATIF traces were inspected.
- Refinement `46c37a98-eb9f-4ac9-8a2a-80a9fe078be5` completed in
  `ge-plugin-run-ljstd` with Trace-to-Skill 0.2.0. Its evidence packet contains
  651 sources and five editable files; staging retained 672 files totaling
  113,820,360 bytes. The packet serialized to 345,087 bytes. This exceeds the
  removed 499-source limit without exceeding the separate 16 MiB packet limit.
  The retained packet includes 10 analyst-execution sources: CLI logs and native
  plus ATIF traces for the selected analysis's main agent and two subagents.
  These are the analyst's own execution evidence, alongside 621 benchmark-execution
  sources, 19 report sources and the human requirement. Plugin evaluations reuse
  the saved benchmark evidence; they do not rerun the original benchmark tasks.
- The browser displayed the candidate diff and opened its cited report sources.
  Only `analyze-runs/SKILL.md` changed: one paragraph asks the analyst to separate
  observations, hypotheses and unknowns, require direct evidence for leakage
  claims, and propose controlled comparisons with the grader unchanged.
  The candidate's native trace and 20-step ATIF trace were retained and checked.

The baseline is Run Analysis 0.5.0 overlay
`8f74fff8-5bba-422e-a352-da2ed2b35107`; the candidate overlay is
`f001bb5a-afae-4520-8333-8fdbd21074ca`. The historical report did not retain its
original skill bundle, so the candidate records that limitation instead of
claiming that the current baseline produced it.

## Paired evaluation and activation

The browser launched comparison `a1478571-0fd6-4743-9e85-48b104402e56` on private
benchmark `a3147b09-b00d-4b0d-8863-4044ed5eaf96`:

| Arm | Run group |
| --- | --- |
| Baseline | `e0d4ad38-6863-4440-a5ef-ac3eef690963` |
| Candidate | `17179d8c-2fc2-4c4b-be48-0717d528e7d3` |

Both use the same three imported task archives, Codex 0.159.2,
`openai/gpt-6-luna` with medium effort, Codex `gpt-6.1-sol` grading, one round,
and GCP Batch. The persisted launch requests match after removing the overlay
ID. Each arm admits one trial at a time.

Execution-side fetches succeeded for all three real cases: 372, 1,306 and
6,906 files respectively, with zero omitted or unreadable files and no incomplete
inputs. The largest case read 259,118,501 bytes. The baseline's original skill
and the candidate's added paragraph were each observed in their live traces.

The first baseline case, `ra-2e58999a`, scored zero because four generated task
analyses cited paths the structural checker could not resolve. The agent's own
checker and final response reported those errors before grading. The first
candidate case, `ra-6596d796`, scored 0.869 and passed the structural check;
synthesis scored 0.5714. These are different cases and do not establish an
improvement. Their retained native traces, reports and Harbor-valid ATIF traces
were inspected.

Both arms have also completed grading for `ra-be80aadf`: aggregate reward is
0.5107 for the candidate and 0.4655 for the baseline. Their retained reports
pass the structural check, include all 6,906 input files and have valid nine-step
ATIF traces. The candidate's analysis score is 0.7381 versus the baseline's
0.5476; synthesis is 0.5714 versus 0.7143. Both score 0.8333 for evidence and zero
for recommendations: their structured suggestion lists are empty, and the grader
finds no concrete, testable change in the general advice. Neither receives a
hazard penalty. This single matched case shows mixed quality, not an established
improvement.

The candidate's live `ra-2e58999a` execution subsequently reached `finish` and
reported five invalid task analyses: `vo-t01`, `vo-t02`, `vo-t04`, `vo-t06` and
`vo-x4` assigned error types to executions marked as passed. Its final answer
acknowledged the incomplete report. The grader confirmed those failures and
recorded zero for every reward dimension, with no execution exception. All 372
input files were read, with no omissions; its nine-step ATIF validates. The
validation failures are retained rather than repaired outside the run.

The hosted run-group view shows the candidate complete with three scored attempts,
zero void and zero unscored attempts. Its displayed rewards are 0.869, 0.5107
and zero, matching the retained results. The baseline view also shows three
scored attempts, zero void and zero unscored attempts.

The final baseline agent, job `6e265276-437a-4e83-bff6-24e46df79a2a`,
completed at 22:19:37 UTC after about 65 minutes. Its retained report passes the
structural check and includes all 1,306 files, with no omissions or unreadable
inputs. Its 27-step ATIF validates, and its native trace ends with
`turn.completed`. The output manifest and selected artifacts were checked against
their CAS hashes. Its grader completed with reward 0.3785 and a -0.5 hazard
penalty for citing a nonexistent `draft-analysis.md` file.

| Case | Baseline reward | Candidate reward | Baseline synthesis | Candidate synthesis |
| --- | ---: | ---: | ---: | ---: |
| ra-2e58999a | 0 | 0 | 0 | 0 |
| ra-6596d796 | 0.3785 | 0.869 | 0.8571 | 0.5714 |
| ra-be80aadf | 0.4655 | 0.5107 | 0.7143 | 0.5714 |
| Mean reward | 0.2813 | 0.4599 | — | — |

This is one round across three cases. Both arms score zero on `ra-2e58999a`.
Candidate synthesis is lower on `ra-6596d796` (0.5714 versus 0.8571) and
`ra-be80aadf` (0.5714 versus 0.7143). The higher aggregate mean does not
establish reliable improvement.

At 22:31:31 UTC, the Task QA UI activated refinement `46c37a98` privately for
`dev-admin`, recording the mixed results and the planned rollback in review
feedback. Cloud SQL retained the activation with no predecessor and both arms'
three scored attempts. A fresh Run Analysis launched through the source run's
`GE analyze` control at 22:32:24 UTC: analysis
`363c76d5-7700-4a84-b94b-161d387ec141`, producer `run-analysis@0.5.0`,
Codex `openai/gpt-6.1-sol`, candidate overlay
`f001bb5a-afae-4520-8333-8fdbd21074ca`. Cloud Run execution
`ge-plugin-run-9znnh` succeeded at 22:41:13 UTC. Its native trace contains the
candidate paragraph, its report check passes and its three ATIF traces validate
with 25, 19 and 8 steps. The report manifest is
`sha256:3832c8736ef0dcb626c924a5dfb29c231e9300574c6e0fecf3a66816117bcc89`.
Downloaded report artifacts match their CAS hashes. The hosted report initially
returned HTTP 502 and then the app error page; reopening it later rendered the
summary successfully without captured browser errors. The failure's cause is
not established.

The Task QA UI rolled back the private activation at 22:44:24 UTC. Cloud SQL
records the rollback and a null active refinement, restoring the shipped skill.
Analysis `2526eb68-1e8e-4dd5-a4e4-9a5cdcf46155`, launched through `GE analyze`
at 22:47:58 UTC on the same retained source group, records Run Analysis 0.5.0
with no overlay. Cloud Run execution `ge-plugin-run-s8mwq` succeeded at
22:57:39 UTC. The native trace contains the entire 7,473-byte shipped skill
(excluding surrounding whitespace), and none of the native traces contains the
candidate paragraph. The report check passes; its three ATIF traces validate
with 23, 21 and 8 steps. The report manifest is
`sha256:7ef95f37313343a2d97110898cd51f3c75858ed423dee144a1662554cd54e68d`.
All six Markdown/CSV artifacts match their CAS hashes. The browser rendered its
summary, including the same 1,306 retained inputs, two infrastructure failures
and eight tasks that never ran. The Task QA panel displays the revision as
`rolled_back`, and retains both evaluation links and review feedback.

The lifecycle check proves candidate delivery and restoration, not improved
analysis quality.

## Report citation verification, October 16, 2026

After PR #989 deployed, the hosted browser reloaded analysis
`2526eb68-1e8e-4dd5-a4e4-9a5cdcf46155` and clicked its `Unclassified` citation.
The capability summary rendered inside the same viewer. Its nested citation to
`sections/unclassified/tasks/ge-x632.md` opened the retained task report and
selected `ge-x632` in the navigation. Returning to the master summary and clicking
`results.csv` rendered both recorded execution rows. The analysis URL stayed the
same, and no browser console errors were captured. These checks used the original
retained report without modifying it or launching another trial.

The deployed task report also rendered prefixed heading IDs. Section-fragment
scrolling is covered by the failing-before/passing-after UI regression, including
duplicate headings and repeated same-file clicks; these retained reports contained
no fragment citations, so the real-data browser check does not establish that case.

## Release evidence

PR #964's merge `f9c9086ea1d1778dab896342679f4e7daa0eda5f` moved generated
evaluation inputs to `/opt/analysis-eval/inputs`, outside the skill directory
that candidate injection replaces. The instruction, image and report collection
use that location. The three real cases were regenerated and imported through
the app before the paired evaluations above. Build `38771747165` completed,
migration `38772338652` reported nothing to apply, and deployment `38772398916`
reported the exact merge healthy at 16:54:12 UTC.

PR #977's merge `c6a7e135c855b24f05775938ad7dc6c8db60f4a4` built and deployed
automatically before the successful refinement. Build `38797599636`, migration
`38797877990` and deployment `38797929934` were checked from their logs; migration
had nothing to apply and the exact merge reported healthy.

PR #980's merge `063b58bbe094130e7eed353210057bd1ed1510da` built and deployed
through `38801678518`, `38802018661` and `38802073342`. The deployment log reported
the exact commit healthy and updated plugin execution. The live schema
`d842e1c79a30` matches the release payload. In the hosted browser, task
`908fcfd6-d772-4cd4-a005-9bc949ed689a` loaded all 23 rubric criteria, including
the `answer-leak` criterion with weight -1.

PR #989's merge `2fb0ef581d1cd713007c50095bb5efb3f5e705f0` built through
`38825841863`; migration `38826593040` reported nothing to apply. Deployment
`38826626843` reported that exact merge healthy at 00:05:04 UTC on October 16
and completed the plugin-job and worker updates. Its payload names schema
`f15c0a8b9e21`. The earlier Deploy run `38825831256` released `1993bf0e`, despite
showing the newer merge as its workflow head; it is not the citation fix's release.

## Earlier isolated acceptance

The record below predates the hosted checks above. Its temporary packaging and
local callback setup describe that earlier attempt, not the current flow.

# Local acceptance, October 15, 2026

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
