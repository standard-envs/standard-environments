# Task QA acceptance

## Local Antigravity record, 2026-10-18

AGY 1.4.2 with `gemini-4-argon`, low effort, ran in a private HOME using a private
copy of the existing local subscription credential. Shared plugin settings and
production rows were unchanged.

Native conversation `3c969a85-f184-46b3-b6a4-37b51a29a971` called the declared GE
MCP tool, retained its synthetic evidence marker over repeated turns, then recovered
the same marker and native ID after checkpoint restoration into another HOME.
The trusted broker held the capability; the native process received only the stdio
relay. The restricted custom agent refused explicit file, command and web requests.
A native SIGINT probe returned an interrupted result while keeping its process alive.
Deterministic adapter tests also cover pending-tool cancellation, stale turn epochs,
malformed guard inputs, repeated turns, disconnects and resumed usage.
The native CLI silently starts a new thread for a missing `--conversation` ID;
the adapter rejects missing SQLite state and any changed native ID before a turn.

The final native checkpoint retained the transcript, usage stream, a 2,612-byte
Harbor ATIF and the encoded SQLite state. Input usage was 5,900 then 3,100 tokens;
the resumed turn recorded 3,346 new tokens. The restored cumulative counters were
not charged again. SQLite tests use the measured native DDL and verify WAL snapshots,
nested protobuf masking, obsolete-secret removal, unknown-schema refusal and integrity.

A Skill refinement execution used the shipped Trace-to-Skill manifest and checker,
generated `SUMMARY.md` and `candidate.json`, and retained report manifest
`sha256:fc80e6b6c60fafcd063f5d9d1b4d70816f3848d8000c6fb4f60b8fb34aba43b7`.
Independent candidate validation bound its changed file and cited source to the frozen
synthetic packet. Native traces and Harbor ATIF were retained with the report.

Run analysis used the shipped comparison manifest, preparation and final checker on
two synthetic reports. It retained `SUMMARY.md`, `results.csv`, `ledger.tsv`,
`run.json`, `recommendations.json` and `metrics.json` in report manifest
`sha256:7240f42408e7bf8a45e6e64d45f854e4da12e60dabc9f91d7adfde0b4e630ec5`.
The exact matched task moved from 0 to 1, and the retained metrics reported one
improvement with mean paired delta 1. Native traces and Harbor ATIF were retained.

These model calls exercised local subprocesses and a local launcher that forwarded
the runtime's HOME and environment. They do not establish Cloud Run sandbox behavior,
hosted networking, deployment or browser-to-provider acceptance. Local scripts and
outputs are under `~/.cache/ge-plugin-agy-probe/`; credentials are excluded from this
repository and from the retained acceptance outputs.

## Hosted live record, 2026-10-15

Session `febbc6cd-af61-4cb0-987b-e7df6b367289` completed open chat without
selected evidence and then answered from selected retained reports through the
hosted browser, Cloud SQL and Cloud Run. After an earlier HTTP 502 required a
reload and retry, a later idle-resume turn completed on the same native thread
without either. Its native trace and 23-step Harbor ATIF were retained and checked.

The same panel produced a Trace-to-Skill candidate and launched a three-case
paired evaluation. All six trials have scored, and temporary private activation
is recorded. A fresh analysis completed with the candidate paragraph in its
native trace, a rendered report and three valid ATIF traces. Rollback restored
the shipped skill; a new analysis completed with the full shipped skill in its
native trace, a rendered report and three valid ATIF traces. Relative report
citation navigation passed the hosted check after PR #989 deployed on October 16 UTC. The
[hosted refinement record](../skill-refinement/ACCEPTANCE.md#hosted-acceptance-october-15-2026)
contains the run identities, release evidence and current limits. The older local
records below do not establish hosted acceptance for their other cases.

## Regression and live-case checklist

Run the deterministic suite from the repository root with an isolated
`GE_API_TEST_DATABASE_URL`, then exercise the live cases below with the configured
Codex credential. Never use production rows as test fixtures.

```sh
uv run pytest services/api/tests/test_task_qa_api.py services/api/tests/test_task_qa_tools.py packages/ge-core/tests/test_conversation.py services/worker/tests/test_task_qa_activities.py -q
cd web && pnpm exec vitest run src/components/task-qa.test.tsx
```

| Case | Required evidence |
| --- | --- |
| No selected runs | Explain task instructions; explicitly leave measured quality and cost unknown. |
| Multi-step task | Identify real `steps/<step>/instruction.md` files and retain their exact paths. |
| Nested ATIF | Preserve child session and step IDs; paginate large steps without claiming the preview is complete. |
| Malformed trace | Say unavailable, retain its digest, and do not infer an outcome from missing data. |
| Scope and revocation | Refuse unselected evidence and deleted historical sources after resume. |
| Prompt proposal | Prepare only selected prose, show an exact diff, and leave draft bytes unchanged until approval. |
| Stale approval | Refuse the entire proposal and preserve the intervening manual edit. |
| Prompt experiment | Freeze revision IDs, show all arm differences, and reject changed judge/model settings. |
| Reconnect and idle | Restore messages without replaying the user request; resume the same native thread after idle shutdown. |
| Stop | Interrupt the turn while preserving its answer and a usable conversation. |

## Local live record, 2026-10-13

The private Code Review task `code-review-team/vo-t01` was copied read-only into an
isolated local database and CAS. Codex `gpt-6-luna`, medium effort, inspected the
configuration, real step instructions and orchestrator skill. It left scores and
cost unknown because no run evidence was selected. A subsequent generation resumed
the native conversation and prepared a tests-reviewer prompt diff. Browser approval
saved that exact diff. Refresh restored the conversation, proposal and exports. Stop interrupted a
subsequent live turn and returned the panel to ready.
The idle test used 15 seconds; the production default remains ten minutes.

A separate one-step acceptance fixture asked for `ORIGINAL` in `answer.txt`.
The model proposed replacing that word with `EDITED`; approval through the QA API
created draft revision `1e3a7d73-3981-4649-9c93-e1edd5f7c500`. Materializing the
frozen CAS revision and comparing it with the original showed exactly one changed
file: `steps/answer/instruction.md`.

Both bundles ran in Harbor Docker with Codex `gpt-6-luna`, medium effort, one
repetition each and the same deterministic verifier. The committed arm wrote
`ORIGINAL` and scored 0; the edited arm wrote `EDITED` and scored 1. Both completed
without trial errors. This checks that approved step text reaches execution; it
is not a claim of Code Review benchmark improvement.

The acceptance runtime used a local broker adapter. The two Harbor commands ran
locally against the approved bundles, outside Temporal run-group dispatch. Hosted
Cloud Run networking, deployment and end-to-end hosted comparison dispatch remain
unverified by this record. Browser and model traces remain local private evidence;
this repository does not contain credentials or copied Code Review source material.


Review regressions were checked against the pre-fix commit: 13 selected cases
failed before the fixes and passed afterward. They cover stream masking, native
turn deadlines, credential rotation on exit, tool refusals, companion digests,
queued Stop, chat titles and execution-configuration privacy. Additional database
tests exercise frozen run/report scope, atomic repository skill approval, retained
comparison overlays, concurrent Stop, dispatcher recovery and worker cleanup.


The full affected Python sweep completed with 15,367 passed, seven failed and five
skipped. The seven cases then passed in a 41-test focused run after updating the
new plugin's integration contracts and correcting two test fixtures that also
failed on unchanged main. The connection-count case passed unchanged in isolation.
Only tests and documentation changed before the initial push; the full Python
suite was not repeated. The complete web suite passed: 177 files, 3,056 tests.


GitHub review follow-ups restrict conversations to their owner, reduce idle evidence
authorization work, share the trial-detail service and split the chat UI into focused
modules. The affected API suites passed 546 tests; the focused chat UI/client tests
passed six. Three ownership/polling regressions failed against the earlier code and
passed after the changes. Real artifact tests cover selected reads, unselected trial
refusal and private-principal refusal, including scrubbed content and provenance.


Further review coverage verifies exact task manifests for direct draft runs and
committed/edited group arms, refusal of ambiguous or removed source bindings, and
separate injected skill reads. Trial projections retain source URLs and digests.
The combined QA API, runtime and packaging checks passed 72 cases, including
missing-file refusals and ordinary step paths that share an injected skill name. Benchmark deep-link and chat tests passed
83 cases; deployment-template checks passed 29. The benchmark picker loads members
when QA opens from Runs or Prompts, and the worker API URL belongs to the worker's
control-plane environment section.


Integration with main at `84f1941ee` passed 344 API/worker cases and 121 web cases,
including the shared trial projection, retained artifacts, worker lease handling,
draft cleanup, benchmark entry points and task inspector. API/worker mypy checked
293 sources; TypeScript, Ruff, OpenAPI, single-head schema and OKF impact checks
passed. Blocked-storage regressions reproduce the pre-fix creation error and
uncaught selection exception; all eight chat/client tests pass after the guard.


The final lifecycle review passed 78 API cases and 13 native conversation/session
cases. Shared workspace errors preserve status codes and scrub upstream details
without importing sibling routers. A fake-server subprocess exits mid-turn;
the tests verify prompt failure, retained partial trace and session cleanup. Removing
the transport-close exception makes both cases time out. Runtime setup, checkpoint
restore/publication, interruption and turn streaming now have focused helpers.
Mypy checked 264 sources; scoped Ruff and OKF impact checks passed.

After these changes, the local native runtime resumed the private Code Review
conversation, read its selected `task.toml`, and answered that it defines eight
steps with the exact task-inspector source link. The browser returned to ready.


A later review checked restored failure reasons, history beyond fifty sessions,
immutable draft citations, and comparison configuration. Eight API and four UI
regressions failed before their fixes; the combined affected evidence API checks
then passed 45 cases and the four UI suites passed 100. The existing QA API suite
also passed in the 25-case terminal/proposal run. TypeScript and mypy (263 API
sources) passed. Source-view tests advance a draft after execution and verify
the citation still returns the prior revision in direct and run-group cases,
while another principal and unknown sources receive 404.

The native runtime performed another real task-file read after the changes.
The retained source opened in the browser's new read-only view with matching
manifest and file digests. This remains local acceptance, not hosted deployment.


Detached tool-reply coverage reproduces an unhandled BrokenPipeError when the
transport closes before the reply. Its completion callback now observes the
exception and reports only its type; cancellation stays quiet. All 15 native
conversation/session cases pass, including after extracting the remaining turn
dispatch and failure-recovery blocks with checkpoint and masking order preserved.


The workspace service-boundary cleanup passed 75 prompt-workspace, QA and
terminal/proposal API cases. Both services now use the same public synchronization
and draft-inspection operations, with no duplicate implementation.


The staged-image test loads Task QA from the actual image staging root and renders
its instruction using the staged skill. Four staged corruptions (conversation flag,
missing skill, changed skill bytes and missing instruction) each fail the test;
the restored image-builder suite passes 26 cases. This tests staging, not Docker.

A pinned Codex 0.159.2 request capture used a fake credential and local inference
endpoint with the production session arguments. Its advertised tools contained no
shell, execution, browser or web-search tool. No inference or external credential
request was performed. The shell-exfiltration review finding did not apply to this
command; the read-only sandbox is an additional boundary.


Checkpoint responsiveness and cancellation regressions both fail on the synchronous
implementation and pass after moving staging off the event loop. All 17 native
conversation/session cases pass. A removed-step import regression fails before
filtering rebased edits to surviving paths; all 51 workspace API cases then pass,
preserving the root and remaining step edits on the new draft.

The plugin-settings regression reproduces Admins only being displayed while Everyone
was submitted. Conversational settings now normalize that saved value; all seven
settings UI tests pass, with TypeScript and scoped ESLint clean.


Startup Stop coverage reproduces the idle session and Cloud Run launch races before
the fix. The affected QA API and worker suites pass 22 and 11 cases afterward.
A 51-run UI case selects across pages, returns to the first page, deselects an
earlier run and verifies the final evidence selection; all eight chat tests pass.

Prompt snapshots cover draft root/step instructions and repository instructions/skills.
Restoring the former mutable-link implementation fails all four cases; the fix
passes all four and the combined API suites pass 67. The source-view UI test passes.
These cases retain cited bytes across edits, approvals and later selection changes,
check owner/turn/source authorization, and preserve scrubbed display.

## Claude Code adapter verification, 2026-10-14

Claude Code 2.1.296 completed two turns through GE's SDK MCP bridge against a
controlled local Anthropic SSE endpoint. The endpoint requested `ge`, received
selected fixture evidence, and returned a fixed answer. Its advertised tool list
contained only `mcp__ge__ge`. A second probe closed the process, copied the native
checkpoint into a fresh HOME and successfully resumed the same session.
Harbor converted the resulting native transcripts to ATIF. The sanitized native
fixture is retained in `packages/ge-core/tests/data/claude_live/`.

The Linux release archive's SHA-512 and `package/claude` member matched the registry
pin. The actual process probes used the same CLI version on macOS. These probes
verify protocol framing, tool dispatch, resume and conversion; they do not verify
live Anthropic inference, subscription refresh, the Linux image or hosted Cloud Run.

A real Claude one-shot process also used the pinned run arguments against the local
endpoint, executed its Write tool and produced the expected report fixture. This
checks the second plugin execution mode without a provider inference call.

The focused harness/plugin suites passed 150 tests; plugin settings, QA API and
worker activity suites passed 81. Settings and chat UI suites passed 16 tests.
Ruff, scoped mypy, TypeScript, scoped ESLint and OKF impact checks passed. The API
suite's stale run-analysis producer-version assertion reproduced on a fresh test
database and was updated to the existing 0.4.1 manifest.

Independent review found startup checkpoint, API-error and text-block regressions.
All three tests failed before their fixes and passed afterward. Startup now publishes
a native ID only with a retained transcript; it does not silently discard established
history when a checkpoint is missing. Additional tests cover native permissions,
credential-error masking, cancellation, concurrency limits and pinned binary lookup.

After the review fixes, the core suites passed 158 tests and the API/worker suites
passed 81 again. Scoped Ruff and mypy passed. The existing 16 passing web cases
were unchanged by these backend fixes.

## Live Cloud Run recovery (2026-10-14)

A Codex `gpt-6-luna` turn submitted from the local UI completed through the
shared Cloud SQL database, Cloud Run plugin job and hosted capability broker.
It read 11 selected task sources and returned a four-task recommendation. The
browser rendered the answer and returned to ready. The native artifact reported
`atif_status=converted`, and the retained ATIF download returned HTTP 200.

Recovery required the callback URL in both worker environments, a tunnel rule
limited to the three runtime callback endpoints, and the worker IAM condition
for `ge-task-qa-` session-generation secrets. Invalid capabilities returned 401;
the ordinary session route did not reach the API through this tunnel rule.
The exact-prefix Terraform regression failed before the IAM correction; all four
GCP Batch Terraform tests passed after it. This run did not test Claude Code,
idle resume, prompt approval or comparison execution.
