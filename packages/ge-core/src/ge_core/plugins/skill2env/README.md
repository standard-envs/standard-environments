# Skill2Env in My Tasks

Skill2Env converts an external agent skill into a Harbor task: an instruction,
project or other working environment, verifier, rubric, and reference solution.
Harbor then runs an agent against that task and grades its output.

The [OKF walkthrough](../../../../../../okf/architectures/skill2env.md#what-the-tool-does)
explains the inputs, Dockerfile authoring, validation and saved portfolio task.
The app accepts a public GitHub project at an exact commit. The standalone local
plugin accepts a local checkout at a commit, including projects unavailable publicly.

The converter is based on [NVIDIA Research's Skill2Env](https://github.com/NVlabs/Skill2Env),
pinned to `3fe416cecfeb1ac1d62bd1b5e799f8f248c5ba91`. NVIDIA's Apache-2.0 license
and notices remain in [_upstream](./_upstream/). Imported skills and project assets
retain their own licenses. The [paper](https://github.com/NVlabs/Skill2Env/blob/main/paper/Skill2Env_arXiv.pdf)
describes the generation pipeline, Oracle/NOP controls, and manually reviewed S2EBench.

## Package and platform integration

Skill2Env ships inside `ge-core` as `ge_core.plugins.skill2env`. Its built-in
registration declares the job kind, selected backend, runner and NVIDIA source.
GE's platform handlers live in `ge_api.plugins.skill2env`; the shared worker
calls preparation, progress, credential reconciliation and completion through the
lifecycle registry. Ownership, private portfolio import and sharing approval stay
in the existing platform services.

To add another bundled creation tool, register its descriptor in
`ge_core.plugins.registry` and its platform handlers in `ge_api.plugins.registry`.
The worker derives its kinds from those descriptors and dispatches the handlers;
it does not load external plugin code at runtime.

Hosted conversion defaults to GE's ordinary GCP Batch runner image. Its trusted
launch command selects `ge_core.plugins.skill2env.runtime` through the common
bootstrap. The creator authors task Dockerfiles; the execution VM builds those
agent/world and grader images on demand. Optional phase image overrides must
use the converter entrypoint. Each phase receives the worker's wheels through
`RunnerCode`.

Local Docker also requires the existing egress sidecar image setting. Set
`SIDECAR_DIGEST_REFERENCE` to an operator-verified repository reference ending
in `@sha256:<64 lowercase hex characters>`, then export it before starting GE:

```sh
export GE_GCPBATCH__EGRESS_SIDECAR_IMAGE="$SIDECAR_DIGEST_REFERENCE"
```

This setting selects the image on the local Docker daemon. Both local phases
pull its pinned digest and include that reference in a trusted, process-local
Harbor build context. Its content-addressed aliases cover the creator network
and the native Docker platform, so another image pin cannot overwrite them.
Readiness refuses a missing or mutable reference and invalid hostname allowlists.

## Using the app

1. In **My Tasks**, click the **Skill2Env** tile to open the conversion form.
   Supply a public GitHub skill URL, upload a ZIP,
   or search the GitHub-backed SkillHub index.
2. Preview and select the skill. A skill can be one `SKILL.md` or a directory
   containing references, scripts, and assets. Preserve the files it references.
3. To use your own project, expand **Use a project at a commit** and enter its
   public GitHub repository URL, full 40-character target SHA, and assignment.
   For a code review, also enter the full comparison SHA. Both commits must
   exist in that repository. Leaving this section empty lets the planner choose
   starting material as before.
4. Choose a saved native Codex credential, an available model, and a task limit.
   The default conversion model is `gpt-5.6-sol`, with `xhigh` reasoning.
   The picker intersects the credential's live model choices with the converter's
   accepted reasoning levels.
5. Start conversion and inspect its progress. The planner identifies workflows;
   creators define both task Dockerfiles; a separate packaging phase checks
   structure and freezes dependencies without launching Oracle/NOP trials.
6. Inspect the retained private draft in the portfolio. Choose a trial against
   that version or append it to an owned private benchmark. Explicit revalidation
   requests Oracle/NOP; saving does not claim their scores.

The tile starts collapsed. Closing it preserves your inputs and continues polling
active conversions; it does not cancel a job.

Conversion is disabled by default. Hosted generation uses the configured Batch
runner image and runner account. The execution host builds the bundled authoring
Dockerfile on demand; separate creator images and phase accounts are optional
overrides. Existing run isolation remains enforced. The local results
below do not prove the hosted worker works. Browser conversion and portfolio
import have been exercised separately. See the
[architecture and enablement requirements](../../../../../../okf/architectures/skill2env.md).

### Use a real project

For a review task, supply:

```text
Project repository URL: https://github.com/theskumar/python-dotenv
Target commit SHA: 2592a17ebc2ac1381aa30c48d7ff2005cc8be5f6
Comparison commit SHA: 751f8c148222e58aa173c83c4e5e6cfccb2cc124
Assignment: Review the actual diff for actionable regressions in set_key value
escaping and round-trip behavior. Cite file/line evidence and a reproduction
for each finding. Write /workspace/output/review.json and leave the checkout unchanged.
```

The selected skill provides review methods; the project and assignment determine
what the solver reviews. A saved generation records both original SHAs and the
assignment. Retrying an uncertain submission preserves all three inputs and the
same request key; changing a commit requires a new request. A partial project
section requires a repository URL instead of silently dropping the other fields.
Conversions admitted before these fields existed remain importable after deployment.

The execution host fetches only the requested commit objects using the trusted
creator image, the generation network allowlist, and no mounted model login.
It runs no project setup during acquisition. The original snapshot is kept
outside creator workspaces; planning, retries and parallel variants receive
separate copies. A supplied repository that cannot be acquired fails conversion
rather than causing the creator to substitute a fixture.

The creator defines `environment/Dockerfile` for the agent/world and
`tests/Dockerfile` for the separate grader. The world copies `environment/project`
to `/workspace/project`; private answers and verifier code belong in the grader.
The owner can inspect these recipes before choosing a normal trial. The ordinary
GE source builder builds both role images on demand from their Dockerfiles.
This project input does not introduce another platform or creator-image setting.

GE's CAS stores regular files. Git link blobs therefore travel as regular files
with `core.symlinks=false`, while the original Git tree keeps their symlink modes.
The world Dockerfile persists link support with
`git config --local core.symlinks true && git reset --hard HEAD` inside the container. Source bytes, executable modes, Git objects and original
refs, Git configuration, hooks and attributes are checked before retaining a candidate.
Only `.git/index`, `.git/logs/**`, `ORIG_HEAD` and `FETCH_HEAD` may change during inspection. The task includes `project-input.json`, and its private
creation receipt references the original snapshot in shared CAS. No project
snapshot or runner wheel is written to the Batch bucket's `sha256/` prefix.

For supplied projects, the host task writer adds a fixed Harbor `verifier.collect`
hook that captures the actual post-solver checkout as `/workspace/output/project.tar`.
The archive contains a top-level `project/` directory. The task retains regular
output artifacts instead of a live project directory or an ancestor such as
`/workspace` that recursively includes its Git symlinks.
The separate grader extracts with Python `tarfile` and `filter="data"` inside its
container. It checks the actual captured source without resetting it, and Git
commands trust only that checkout through `-c safe.directory=<exact path>`. The
execution host retains the archive as bytes and never extracts it. The creator
can request an execution user through optional `agent_user`, including an override
of the image default. Before retaining any authored task, the validation phase
builds its world with GE's ordinary source builder and runs a credential-free,
offline identity probe through `/bin/sh` without host mounts; Bash is not required.
For supplied projects, Git enumeration must succeed before link checks. The probe checks the selected HEAD and unchanged
tracked files/modes and an index matching the target, allowing untracked installation
outputs. Reachable objects from the target and supplied comparison must remain available,
respecting the acquired shallow-history boundary. Connectivity checks verify object
presence, not blob integrity. Link-bearing targets must retain symlink support for
later solver checkouts; an unset true default is allowed.
Host snapshot binding includes Git configuration, hooks and attributes; an authored
Dockerfile can change those inside the image. The probe uses image-owned tools,
which can forge their output; it establishes runtime compatibility, not hostile-image attestation or sharing approval. It reports the actual
execution UID. The host preserves an explicit user override or the built image's
safe user/group setting as Harbor's `agent.user` for native-login ownership.
Unusual image names use numeric IDs only after a second offline probe confirms
identical UID, primary GID and supplementary groups. Probe and image-inspect results
use framed output so Docker and container warnings remain diagnostics rather than
invalidating the user identity. This covers inherited,
multi-stage and ARG-selected image users without reading Dockerfile USER lines. The separate
grader is built later by the ordinary trial. The creation receipt references the
world build journal; storage sync and purge traversal retain that journal and the
original snapshot. Every generation retains its receipt and build journal, including
intermediate revalidations after the current receipt changes. Non-project tasks
record identity and build evidence under `world_identity`; project tasks retain
`project_world` and the additional Git checks.

Project intake currently supports public GitHub repositories and full lowercase
40-character SHAs. Fetch and temporary checkouts use a container tmpfs bounded to
128 MiB and 20,000 inodes. Acquisition copies only the admitted target to host output.
Project acquisition accepts at most 64 MiB and 5,000 entries,
including Git objects and directories, before calling the planner. This leaves
half the 128 MiB/10,000-entry whole-task limit for authored Dockerfiles, tests,
solution and metadata. Creator output can still exceed that whole-task limit
and fail conversion. Both target and comparison revisions reject submodules and
LFS pointers. Git links stay regular blobs during transport; absolute links and
links escaping the grader archive root fail acquisition. Compatible relative links
remain supported. Oversized fetches or temporary checkouts fail before planning.
Private repositories and app
uploads of project archives need separate intake support. The local plugin can
prepare an existing checkout, but that is a different input path.

A retained supplied-project creation proves structural checks, a built world and
its preserved tracked checkout. It does not prove a grader build, solver success
or a sound rubric. No-project creation retains its existing structural checks.
Run a real solver to exercise the assignment, and inspect the graded results.
Oracle/NOP runs check the reference and no-op controls when revalidation is
requested. Neither type of trial approves public sharing.


### Supplied-project world probe, 2026-10-07 UTC

The creation-time probe rebuilt the retained python-dotenv checkout at
`2592a17ebc2ac1381aa30c48d7ff2005cc8be5f6` through GE's source builder.
Inherited/multi-stage/ARG-selected UID 1000 and an explicit root override passed.
Recipes omitting the checkout or modifying tracked Python source were refused,
although their on-disk `environment/project` copies still matched the snapshot.
Separate live cases preserved `1000:2000`, a named user's supplementary group,
and an explicit named primary group through numeric fallback. A fake login file
owned by `501:20` with mode 600 was unreadable by `1000:2000`; ordinary root
`chown 1000:2000` made it readable while retaining mode 600. No real login was used.
All seven owned builders cleaned their images, networks, containers and state;
local journals and receipts are in `~/.cache/skill2env/project-input-20261007/`.
These probes validate world packaging and execution identity, not model quality,
grader behavior or hosted image compatibility. The earlier solver evidence follows.

### Supplied-project evidence, 2026-10-07 UTC

A fresh local conversion used the installed Sentry `code-review` skill and the
python-dotenv revisions in the example above. Creation job
`023c0de9-b61e-402e-bc85-a88dd556191b` retained one automatically authored task,
`sha256:b8a9d5fe4aafe50116634999f697b5cb7fc889ee11acea9ff3c1df9363d5a8cc`.
Its original checkout and both Dockerfiles were retained without manual repair.
The first acquisition attempt had refused the repository's four Git symlinks;
that failure led to the link-blob transport described above.

A real Codex/Harbor solver trial, job `391cc0b8-d9b6-452c-83cc-55a86d19bf2e`,
built the world and separate grader from that saved task and completed with a
reward. Schema and finding traceability scored 1; controls scored 0.666667;
reproduction and source preservation scored 0. This exposed two rubric defects:
Git refused the transferred checkout's ownership, and valid backslash-only and
intentional unquoted examples were excluded by undeclared checks.

A separately labelled manual grader revision trusted only the declared checkout
for Git operations and removed those extra restrictions while retaining independent
reproduction and control checks. Regrading the unchanged solver output in an offline
container scored 1 on all five fields. This was a manual rubric correction and
output replay, not an automatic full-score conversion or another solver trial.
The original task, trial and scores remain intact. A retained creation alone is
therefore insufficient evidence of rubric quality.

A separate browser acceptance at `localhost:3037` previewed the public Sentry
skill at `d18b7aa8ba878354e5c348310230e652f7690f9c`, submitted those project
commits through the form, and completed creation job
`7533a068-2558-4a24-8c9c-31359759632e`. It retained private task
`9dadf4b5-776a-40e3-9111-aea9cba89d28` and appended it through the UI to owned
benchmark `96825339-7234-487c-9465-d3efdb0c787f`. This is a second automatic
conversion using the public skill revision, separate from the installed-skill
conversion and manual grader correction above.

The first browser standalone trial, job `37ec5932-76d2-465e-acee-1feaefdfa0c8`,
failed authentication under Codex 0.160.1 despite receiving the saved native login.
Its live project artifact also caused CAS upload to refuse Git symlinks. This failed
trial remains retained as a failed attempt; it is not successful acceptance. A Codex 0.160.0 comparison failed the same way, ruling out a version-only cause.
The generated Dockerfile used `USER solver` without a corresponding Harbor
`agent.user`, so the login upload was owned by a different UID and unreadable by
the solver. The host task settings now carry that user and install the project
collection hook.
The follow-up browser trial below exercises these host settings.


The subsequent browser conversion, job `9689046d-3c5d-44a8-b3d7-efeb1d8a57ef`,
retained private task `51da6d82-06c6-4a91-8d73-5397e67afa8c` with the host collection
hook. Its unchanged task digest is
`sha256:e0fa0a7da7d9e53cc9a4188af261a3af7e922b74f8733c93760ed60050e84fd1`.
A normal standalone Codex 0.160.1 trial first hit `ApiOverloadedError`; job
`b0eaf029-b40c-4067-ad6d-319b9d2d228d` and its failed result remain retained.

The same task then completed under GPT-6.1-Sol/high, job
`8a148b98-4bff-4bc2-af8f-333f14d17721`, trial
`157818b2-9e04-4755-9000-350947014163`, with no Harbor exception. Both role images
built, the solver wrote `review.json`, and the separate grader produced four zero
rewards because the report contained no findings while the draft rubric required
at least one. The solver reported that its cross-binding failures also occurred
on the comparison commit. That disagreement requires rubric review; these scores
do not establish benchmark quality or an automatic full-score conversion.

Postgres retains the trial, and CAS retains the review, both image-build journals,
and the actual checkout archive. The job manifest is
`sha256:7fc7276809ce6dd25c96f5406e96d1a4916c58178cdd206e961d6395d9451440`;
its 337,920-byte project archive preserves the target HEAD and four Git symlinks.
Both jobs' credential copies were cleaned. The browser appended the exact saved
task to the same private benchmark, which now contains two tasks. No candidate
or solver output was edited for this acceptance.

The existing evidence policy marks these Local Docker trials
`verifier_isolation_unproven`; they are not authoritative publication evidence.
Scrubbed run-folder downloads omit the compressed project archive, while the
owned CAS retains it. This test used local CAS and isolated test Postgres;
GCS, disposable hosted VM execution and hosted cleanup remain untested here.
The gate passed 11,397 Python tests and 2,361 UI tests. The retained-browser receipt
and portfolio screenshot are under `~/.cache/skill2env/project-input-20261007/`.

Receipts, image-build journals, original output, diagnostics and manual changes
are under `~/.cache/skill2env/project-input-20261007/real-project-conversion-v2/`
in this development checkout. Hosted acceptance is still pending: the configured
ordinary runner publication does not match this checkout's runner contract.
No cloud job or infrastructure change was made for these local results.

### Local conversion

For a local GE development stack with local task storage, set these values in
that stack's repository `.env`:

```dotenv
GE_SKILL2ENV__ENABLED=true
GE_SKILL2ENV__BACKEND=docker
GE_SKILL2ENV__MAX_PARALLEL_WORKERS=1
GE_SKILL2ENV__CPUS=2
GE_SKILL2ENV__MEMORY_MB=4096
```

The local execution host builds `_upstream/generator.Dockerfile` with the bundled
Codex pin and npm lockfile through GE's source builder. An existing immutable
`GE_SKILL2ENV__CODEX_IMAGE` is an optional override. Stage GE's trusted egress
sidecar locally. Startup tests native command isolation before mounting a usable
login. The worker must include the registered `skill2env_generate` kind if its
kind list is explicitly configured. Restart the local API and worker after
changing their configuration. No cloud identities or cloud resources are needed.

The local supervisor records launch identity and phase progress under
`Settings.runner_work_dir/skill2env`. Separate processes run creation and
validation. The creator gets a protected native login mount; validation starts
after that mount has been removed. Cancellation removes this job's containers,
build state and egress network. A stopped runtime without a completion receipt
fails rather than launching another creator. This local backend is restricted to
the local development environment; it does not establish hosted isolation.


### Default authoring acceptance, 2026-10-07 UTC

A fresh local supervisor converted `~/.agents/skills/code-review/SKILL.md` with
one candidate, the default model, and no creator-image override. It built the
bundled authoring Dockerfile, ran the real planner and creator, and retained a
Sentry-style offline SDK review fixture with separate agent/world and grader
Dockerfiles. This fixture is generated starting material, not a snapshot of the
real Sentry repository. No Oracle/NOP ran during creation.

Creation job `0a0a06ac-8422-406a-b444-ca78c1e831da` retained task digest
`sha256:dd7fdc902c8672f3b28fb8b055642909192f0bfb5f436bc0dd14914b9efb6489`.
The production importer and benchmark services accepted that actual CAS result
on an isolated migrated PostgreSQL database: private draft, no runtime-validation
or security-approval timestamp, idempotent import, first-trial eligibility and
exact owner-benchmark membership. This is service-level acceptance, not browser
or GCS acceptance. The native login file was unchanged and job copies were removed.

An explicitly requested normal Harbor trial then failed while building the
unaltered task. Its Dockerfile requires at least four discovered public tests,
but the fixture contains three. The solver did not execute and no reward was
produced. The original task and failed trial remain retained; saving a draft does
not certify that its recipes build.

A separately retained manual repair adds one public test that middleware rethrows
the original application exception. It keeps the Dockerfile's four-test guard and
the grading criteria unchanged. Because the added baseline file changes the planted
Git history, the private answer key records the new image's actual base/head hashes.
The original task and failed trial are unchanged. All four public tests pass inside
the repaired world image.

Normal local Harbor trial `ed20bcb1-ad2e-4195-aec2-d21848df0625` ran Codex
`0.160.0`, model `openai/gpt-5.6-sol`, against repaired task digest
`sha256:058515596606602f4eb177275cd87f0a702e66b682a8b5f3751b432985d40d59`.
Both task images built, the solver submitted its review, and the separate grader
completed without a trial exception. No Oracle/NOP was run first.

| Grading metric | Actual reward |
| --- | --- |
| Contract and decision | 0.8571428571428571 |
| Coverage requirements | 0 |
| Evidence traceability | 0.5 |
| Precision on controls | 1 |
| Root cause identification | 0.6666666666666666 |
| Senior escalation | 1 |

These are mixed solver results, not a full-score acceptance or proof of improvement
from supplying the skill. Both owned builders and job credential copies were cleaned;
the original native login was unchanged. Explicit app project/commit input and
hosted/browser acceptance remain pending.

Evidence is under `~/.cache/skill2env/default-authoring-20261007/fresh-conversion-v2`:
`receipt.json`, `task-inspection.json`, `portfolio-receipt.json` and
`solver-outcome.json`. The earlier failed local job is preserved beside it;
selecting GE's trusted helper platform corrected its ARM64 sidecar-pull failure.
The separate repair keeps `repair-v1/build-receipt.json`, `repair-integrity.json`
and `solver-receipt.json`, with the Harbor result and grader diagnostics beneath
`repair-v1/solver-work`.

An earlier conversion's **Use this skill again** button selects its retained
source snapshot. It does not download a newer GitHub revision or upload files again.

Sharing requests a security review of an exact task version. Conversion acceptance
does not approve publication or disclosure of trials and transcripts.

## Testing a skill on a real project

Start with one bounded change whose defects can be confirmed independently. For a
code-review skill, the project and PR diff are the target; the skill supplies review
standards. A trace is useful evidence for reconstructing that target, but an ATIF
trajectory alone is not a runnable task.

For a first proof, prefer a small Python change with one confirmed defect, public
APIs that run locally, and a few explicit passing controls. Preserve the actual
project and tests. Reduce the scope of the review rather than replacing the code
with invented fixtures. An incomplete bug fix can be a useful review target;
identify a remaining bug as existing behavior, not as a newly introduced regression.

### 1. Recover the review snapshots

Record the repository, comparison-base commit, reviewed commit, and later repair
commit. An early review records its reviewed commit; traces and force-push events
can identify other revisions. Verify that each Git object is available locally.

The reviewed version need not be the PR's exact opening state. Likewise, an open
PR can contain a completed review-and-repair pair. Record the actual scope rather
than calling those snapshots the opening and closing states.

Use an isolated clone or archives to preserve the working project. Include the
real source, relevant existing tests, dependency manifests, and license. When
reconstructing a two-commit Git history from archives, record the original SHAs in
provenance; reconstructed commits have different IDs.

### 2. Confirm the expected defects

Treat prior reviews and fixes as leads. Reproduce each failure on the reviewed
version and verify the same check passes after the repair. Check that the defect
was introduced within the requested diff or prevents that proposal from meeting
its stated objective. Label existing behavior accordingly. Use synthetic
credentials and local stand-ins for external services.

Separate bugs from preferences, refactors, and unrelated later changes. A closing
diff is not automatically an answer key. Investigate additional plausible findings
before labeling them incorrect.

### 3. Supply the target to the converter

Place a target brief and project assets alongside the skill's references and assets
in a private source bundle. Reference the brief from `SKILL.md`, recording that
local addition and the original skill hash. The current app accepts these through
the ZIP bundle; it has no separate PR-to-task form.

For a PR fixture, prepare the assets in an isolated project checkout. Replace the
commit names below with verified object IDs; retain the selected repository URL,
PR URL, and original skill hash alongside them.

```sh
git archive --format=tar.gz COMPARISON_BASE > private-skill/assets/base.tar.gz
git diff --binary COMPARISON_BASE REVIEWED_COMMIT > private-skill/assets/candidate.patch
git diff --binary REVIEWED_COMMIT VERIFIED_REPAIR -- src/affected_module.py > private-skill/assets/private-repair.patch
```

The private skill directory must already exist. Use a repair limited to the
confirmed behavior, then reproduce it independently before giving it to the creator.

The brief should identify the exact project/change, review assignment, available
assets, expected deliverable, runtime dependencies, and private verification
evidence. Supply the base archive and reviewed patch to keep generation grounded
in the selected project. Retain later repairs and regression tests as creator-only
evidence. Inspect the generated task to ensure they were not copied into the
solver environment or its skill files.

ZIP intake accepts at most 32 MiB compressed, 128 MiB expanded, and 10,000 entries.
It rejects links, special files, duplicate paths, encryption, and traversal.
Keep private traces, credentials, and unrelated project data out of the bundle.

### 4. Inspect and freeze the grading contract

The generated `instruction.md` must describe an ordinary review request without
revealing expected bugs. The environment must contain the actual candidate and
comparison base. Put reference answers, repaired source, and grading probes under
`tests/` or `solution/`, outside the initial environment.

Define correctness from independently confirmed behavior. For a review task,
check defect coverage, relevant locations, triggering conditions, and observable
impact. Executable reproduction probes can substantiate a finding. Test the
probes against both the candidate and a verifier-only repaired copy; a script's
self-reported result or exit code is insufficient evidence by itself.

Assess free-text explanation, severity, and remediation with a calibrated rubric
judge or human review when deterministic checks cannot assess them. Record which
parts of the review remain ungraded. Accept equivalent explanations and avoid
public catalogs of the correct finding IDs. State any required control cases in the
assignment; hidden exact-case requirements can penalize a valid review. Freeze the
verifier and rubric before running the reference solution and solver trial.

A reproduction probe may assert that a defect exists, then fail that assertion
on repaired source. Its observed API calls can still demonstrate the repair.
If the verifier requires normal exit on both versions, state that requirement in
the assignment and ask for observation probes whose assertions tolerate both
outcomes. Do not silently discard valid observations from an expected assertion.
When multiple readers are allowed, replay their actual semantics. For example,
python-dotenv's `get_key` interpolates values, while `dotenv_values` can disable
interpolation. Comparing one against the other can reject valid evidence and
discard unrelated passing cases.

### 5. Run setup and grading controls

Use the trusted GE validation adapter (`engine.validate_candidates` with
`SecuredHarborTrialRunner`) to build pinned images and run Oracle/NOP through
`SourceDockerEnvironment`. Oracle must receive full reward; NOP must receive zero.
These establish that the reference answer is accepted and untouched state receives
no credit. They do not demonstrate model competence or review quality.

Check the artifact manifest even when a trial reports no exception. Precreate an
output directory and collect that directory so a NOP run can retain an empty
artifact set. A missing output file should not produce a misleading clean result.

If generation or validation fails, retain the original result and inspect the
error. Materialize required documentation links because GE rejects task symlinks;
install the project and its required package metadata in the image. Record manual
repairs, recompute the task digest, and validate in a fresh Harbor job directory.
A repaired local task does not establish that conversion succeeds automatically.

Submit deliberately wrong locations, incorrect impacts, and placeholder
explanations. Inspect their scores. A grader that accepts superficial output needs
repair before its scores can support a benchmark claim. Distinguish a genuine
zero reward from an infrastructure or grading exception. A Python verifier must
not catch its own successful `SystemExit` in a broad exception handler.

### 6. Run and inspect an actual solver

Run the accepted task with a real Harbor agent and model. Record the exact task
digest, harness/CLI version, model, reasoning effort, skill digest, and runtime
network overrides. Use the existing native login without copying secrets into
the task or committed configuration.

Allow required package hosts during harness installation and provider hosts during
the agent phase through Harbor's run-specific overrides. Keep the verifier offline;
do not change the task to public network access merely to make a run succeed.

Inspect the trajectory, delivered review, reproduction evidence, verifier logs,
reward, and artifact manifest. Check that the agent actually worked on the project
and that the score follows from its output. Oracle/NOP, mocked adapters, unit tests,
and an importer call are separate evidence from this solver trial.

After one task works, run the same task/model configuration with and without the
original skill. Keep the task fixed and use multiple attempts before claiming the
skill improves performance. Harbor supports job-provided skills through `--skill`;
the conversion input is not automatically installed into the solver.

### 7. Retain private evidence and document the result

Retain task bytes and digest, source provenance, commands, logs, review artifacts,
and the reasons for grading each finding. Record partial results and exceptions.
Private creation can retain the structurally checked version before any trial.
Record later validation and solver evidence against that exact version. Editing
or forking invalidates earlier receipts. Publishing requires separate approval.

## Local evidence

The initial one-file conversion on 2026-10-01 produced a Starlette body-replay
review task. Oracle received full reward and NOP received zero, but NOP logged a
best-effort artifact-copy failure because no review file existed. Wrong locations
and impacts received zero; placeholder prose with correct coded findings received
full reward. Those controls expose a grading limitation, not a successful model review.

The first real-project candidate uses [Harbor PR 6](https://github.com/davidbzyk/harbor-patches/pull/6)'s
incremental review from
`4f028e505c9bef647d95f8fa800e87a6e4a6f8e2` to
`cf6197d05c786134f67795de7a5f7d8e4232eb24`, repaired at
`ed5e3bd2ce5fac5b811da806b5f75785d585f312`. Independent adapter checks reproduced
two failures with four passing controls before the repair; all six passed after it.
Those checks used mocked execution and synthetic credentials.

Automatic generation rejected two documentation symlinks. The retained creator
output was adapted locally: materialize those links, preserve the real source and
tests, install the project package metadata, collect the precreated output
directory, and propagate verifier failures. All 807 source and test files still
match the reviewed commit. The adapted task passed real GE/Harbor validation:
Oracle received 1 and NOP received 0 across all five metrics, with no trial
exceptions or artifact-copy failures. This is evidence for the repaired task;
automatic conversion has not been demonstrated for this input.

An actual Harbor trial then ran Codex 0.146.0 with `openai/gpt-5.6-sol`, `high`
reasoning, and the original installed Sentry code-review skill. Its trajectory
shows it reading the skill and reviewing the real diff. It reported both confirmed
defects and supplied probes that failed on the candidate and passed after the
private repair. Repository preservation, both defect probes, and report
traceability received 1; the control-matrix metric received 0. The trial had no
exception, artifact collection succeeded, and the task digest stayed unchanged.

The submitted controls passed but covered isolation, alias-only selection, and
constructor precedence. The verifier instead required canonical-nonempty with
alias-blank and both-nonempty with canonical precedence for each adapter. The
instruction asked for nearby controls without stating that exact matrix. Clarify
those requirements in a new task version, rerun Oracle/NOP and a solver, and
retain this original score. Manual inspection confirmed that the two explanations
match the reproduced defects; severity and remediation quality remain unscored.
This one trial demonstrates execution, not benchmark readiness or skill benefit.

A smaller case uses [python-dotenv PR 662](https://github.com/theskumar/python-dotenv/pull/662),
from `751f8c148222e58aa173c83c4e5e6cfccb2cc124` to
`2592a17ebc2ac1381aa30c48d7ff2005cc8be5f6`. A parser-only repair from
[PR 680](https://github.com/theskumar/python-dotenv/pull/680), commit
`439f4fe44d632a7a207ed6813053317c44a3a263`, independently fixes the remaining
round-trip defect. Before repair, one terminal-backslash case fails and four
controls pass; after repair, all five pass. This is an incomplete fix of an
existing bug, not an introduced regression.

The first automatic task failed actual Oracle validation because its verifier
caught its own successful `SystemExit(0)` and removed the reward. GE rejected it.
After correcting the creator guidance, a fresh conversion preserved all 21 source
and test files without manual task edits. Oracle scored 1 and NOP scored 0 on all
four metrics, with no exceptions or artifact-copy failures.

The real Codex trial found the defect, compared parent and candidate, passed the
project suite (225 passed, 2 skipped), and submitted a report and API probe. Its
probe validated all three requested controls and reproduced loss of both bindings.
All four metrics nevertheless scored zero: the verifier required normal exit on
both candidate and repaired source, and the probe asserted that the bug existed.
That replay requirement was absent from the assignment. The score is retained;
correcting it requires a new task version and fresh trials. A separate fabricated
evidence control also scored zero in all metrics, with no exception or task changes.
The control supplied a plausible report and printed invented observations without
calling the project APIs.

A third automatic conversion made the replay protocol explicit and passed
Oracle/NOP in five metrics. Its real solver found the parser defect and a separate
existing interpolation limitation. Probe protocol and repository preservation
scored 1; the other three metrics scored 0 because independent replay used only
non-interpolating `dotenv_values`, while the assignment also allowed `get_key`.
The valid interpolation case made the entire submitted matrix differ from that
oracle. The original score and task bytes are retained.

A new local version changes only `tests/oracle_runner.py` and `tests/verify.py`.
It independently replays both declared readers and checks captured observations
against those results. Additional cases still require actual public-API calls;
only candidate failures fixed by the private repair count as confirmed parser
counterexamples. Oracle/NOP passed again. The exact saved report, case manifest,
and probe moved from two passing metrics to all five, with no submission edits or
trial exception. This is a manual verifier repair, not automatic conversion proof.

A fresh Harbor Codex trial on that corrected version passed all five metrics.
It read the original one-file Sentry skill, reproduced the terminal-backslash
defect, supplied all three required controls, and distinguished existing behavior
from the candidate's genuine improvement. The existing suite passed (225 passed,
2 skipped). A fresh fabricated-evidence control scored zero on all five metrics.
Both trials had no exception, collected artifacts successfully, and preserved
task digest `sha256:d9152a34eb193b6e25805e5759432cfd03a7cfc83b0385607a09535401ae99c9`.
Free-text severity and remediation still rely on qualitative inspection. These
runs establish local execution of the corrected task, not skill benefit or hosted
portfolio readiness. The isolated browser user has no saved Codex credential;
normal browser conversion and portfolio launch remain unvalidated.

This grader instruments APIs in the same Python process as submitted probes.
Those probes can inspect or alter process state, so the fake-output control does
not establish resistance to hostile code. Publication review must check this
boundary and the verifier's private files; stronger isolation is still required
before treating these scores as tamper-resistant evidence.
Prefer data-only case manifests replayed by trusted code when that grades the
skill's output adequately. If submitted programs must execute, isolate them from
private grader files and writable audit state, deny network access, and bound
runtime and resources. Retain their artifacts separately from the authoritative
grade. These additional boundaries have not been demonstrated by the local runs.

### Plugin refactor proof: 2026-10-02

A fresh conversion through `ge_core.plugins.skill2env` used the original installed
Sentry `code-review` skill and the python-dotenv PR 662 snapshots above. No generated
task files were edited manually. All 21 project source and test files matched the
reviewed commit. Harbor Oracle passed all four metrics and NOP scored zero.

An actual Harbor trial ran Codex 0.146.0 with `openai/gpt-5.6-sol` and `high`
reasoning. Its trajectory records reading the skill; the submitted review explains
the terminal-backslash parsing defect, cites source lines and supplies four public-API
probes. All four metrics passed. A separate plausible report with probes that printed
fabricated observations scored zero on all four metrics. Both trials collected the
output directory, had no exception and preserved task digest
`sha256:c4c7cf4c7e7354f7e616431f84df0bd2d4e9535d9f700d8389a2cb89b351df19`.
The solver could not collect the full project test suite because the generated
environment omitted `click`; these results validate the submitted probes and grader,
not execution of that suite. Review severity and remediation remain qualitative.

The registered platform handlers imported that exact result into a disposable test
portfolio as a private draft. A foreign reader could not see it, a wrong digest was
refused, and repeated import and benchmark append retained one task and one member.
This was a fixture owner, not the normal browser user's portfolio.

The rebuilt local phase image, `skill2env-runner:plugin-refactor-20261002`, started
the new runtime module with freshly built wheels. It was not pushed or executed on
GCP. Browser checks on port 3004 confirmed source preview, a collapsed tile and
preserved inputs after reopening. That isolated user has no saved Codex credential;
browser conversion, standalone portfolio execution and hosted isolation remain
unvalidated. PR 606 remains closed pending those checks and the later Graphite split.

The evidence directory is `~/.cache/skill2env/plugin-refactor-functional-20261002/`.
Its README links the review, trajectory, grader results, source comparison, private
import proof and image logs. Preserve prior task versions and scores when comparing
these results; one successful trial does not establish that the skill improves an agent.

## Local dependency and credential checks — 2026-10-02

The authoring prompt now requires the dependencies used by retained test fixtures
and an offline collection check during image build. A fresh automatic conversion
installed pinned Click and pytest dependencies and preserved all 21 project source
and test files. Oracle passed five metrics and NOP scored zero. Its actual Codex
solver ran the full project suite: 228 passed and one skipped.

That solver received 1 for controls, defect evidence, probe contract and repository
preservation, and 0.75 for review traceability. Its accurate wording, "older
interacting parser defect, not a regression introduced by this proposal", missed
the verifier's attribution regex. The task and partial score remain unchanged.
A second fabricated-evidence control submitted real output artifacts but called
no dotenv APIs; all five metrics scored zero. An earlier attempt supplied no
artifacts and is recorded as an invalid control.

Native command permissions now deny access to `/skill2env-codex-home`, where the
CLI keeps login state. Before mounting real authentication, startup probes the
same container policy using a fake auth file and refuses if denial cannot be
enforced. Docker probes denied direct, symlink and procfs reads while allowing
workspace writes; a native inference smoke also completed under that policy.
Root containers that cannot establish the command sandbox fail closed.

The local allowlist proxy reached GitHub but refused an unlisted host, metadata,
private addresses and direct bypass attempts. The probe had no auth mount or host
Docker socket. These checks establish the tested local boundary; they do not
certify hosted VM isolation or resistance to malicious verifier code.

Evidence is in `~/.cache/skill2env/dependency-completion-functional-20261002/`.
Local conversion and Harbor trials require Docker and the existing native CLI
credential, without cloud resources. The browser conversion endpoint now follows
the explicitly configured backend; the default remains Batch for compatibility.

A separate fresh conversion for the isolated browser owner passed all five
Oracle/NOP metrics and imported privately through the registered handlers. Its
evidence is in `~/.cache/skill2env/local-browser-functional-20261002/`. Browser
launch testing found that local source admission dropped the exact validation
receipt and then lost the admitted image pins when persisting the job. The fixes
retain private draft eligibility and persist the pins for GE's bounded builder.
Codex setup hosts and inference hosts are distinct registry entries; the task's
explicit offline verifier stays offline. A normal browser launch through the local
worker completed trial `e62c942b-9766-42f9-ae23-5c95b01fa2ff`: all five metrics
were 1, with no Harbor exception or task digest change. Its retained trajectory
reports Codex 0.160.0 and `gpt-5.6-sol`. The browser created a private benchmark
and appended that exact version. Owner reads succeeded; another contributor's
task, benchmark and trial reads returned 404. The Grades tab now displays Harbor's
named reward dimensions when the verifier supplies no aggregate grade.

The normal browser conversion also completed locally, using the owner's retained
seven-file skill snapshot. Task `7fe3facb-44b7-4727-a785-86545ab7ee74` has digest
`sha256:982341971ecc2376563344615cab4447262a309816936f674afddd92db957b38`.
Its worker was killed during creation; the replacement adopted the same supervisor
identity, and the completed job records one attempt. The creator's credential
directory was removed before validation. Oracle scored one and NOP scored zero.
Browser-launched solver trial `8e91c2d9-f4df-47e3-b4fc-7cf4d672fa86` scored one
in all five dimensions; its probe, review and Codex 0.160.0 trajectory are retained.
The browser appended that exact version to the private benchmark. Another
contributor's task, benchmark, trial and conversion reads returned 404.

The browser cancelled a running revalidation of that version. The cancellation
receipt was recorded after its processes, Docker containers, build network and
Compose networks and volumes were cleaned up. No credential directory remained,
and the task digest stayed unchanged. A real Docker regression check confirmed
that resource cleanup preserves another job's network and volume. These local
results do not establish hosted isolation or approval to publish.

Local source bundles, traces, repairs, and transcripts stay outside Git under
`~/.cache/skill2env/`. Their presence on one developer's machine is not a portable
fixture or evidence of deployment. The application stores imported task versions
and validation receipts in content-addressed storage.

### Restacked local delivery proof: 2026-10-03

A fresh isolated delivery database imported the exact browser-converted task above.
This import reused a retained conversion; it was not a new generation. A browser
launch ran Codex 0.160.0 with `gpt-5.6-sol` and `high` reasoning through local Harbor.
Trial `9e967897-6bd0-45c9-9f9a-7beb3c118461` passed all five reward dimensions with
no exception. Its trajectory records the real project suite: 225 passed, 2 skipped.
The Outputs tab exposes the retained `probe.py` and `review.json` collected from
the output directory, with bounded reads and existing credential scrubbing.

The browser created a fresh private benchmark and appended that exact task version.
The owner read the benchmark and membership successfully; another contributor's
benchmark read returned 404. The evidence is retained alongside the earlier runs
in `~/.cache/skill2env/local-browser-functional-20261002/`, under `delivery-*`.
These checks used local storage, the existing native login and Docker. They created
no cloud resources and provide no hosted-isolation or skill-benefit comparison.

After the review fixes and the latest main restack, browser revalidation job
`ebd889da-cf73-4e98-a169-d5191623f486` ran locally with one attempt and no credential
binding. Oracle passed all five dimensions, NOP scored zero, and neither trial
raised an exception. The task and archive digests stayed unchanged; the worker
removed its Docker resources and retained no credential directory. The owner
read the result and another contributor received 404. Evidence is in
`delivery-fresh-revalidation-proof.json` in the directory above.

After the owner authorized reuse of their existing Codex login, a fresh browser
conversion completed with no manual task edits. Job `b7f9c3a3-4d55-43ea-b3a1-517cdd82b3d8` retained private
task `7b8b1e21-16ed-4498-b48a-438a381115b2`, with digest
`sha256:99d9287075a4e929fb7f72fb7083baaf677d385aa16284ea91116b0c0332dc1a`.
Oracle scored one and NOP zero in all four dimensions, without exceptions. Creation
used one job attempt; its credential directory was removed before validation.

The production web build launched standalone Codex trial
`4bbe4f71-8b15-431a-bc7f-303f0730e21e` with `gpt-5.6-sol` and `high` reasoning.
Its public-API probes reproduced the defect, and its project suite recorded
228 passed, 1 skipped. Probe equivalence, round-trip evidence and repository
preservation scored one; review traceability scored 5/6. The generated attribution
regex missed the report's accurate statement that the defect already existed.
The original report, task bytes and partial score remain unchanged; this wording
check is a grading limitation, not evidence that the review's attribution was wrong.

A fabricated-observation control used Oracle's report and case manifest but made
no public-API calls. It scored zero in every dimension without an exception.
The browser opened the real solver's three outputs and appended the exact task
version to the private benchmark. Owner reads passed and foreign reads returned
404. Owned Docker resources and job credential material were removed; the solver's
run folder was retained in local CAS before removal. Evidence is in
`delivery-fresh-creator-proof.json`, `delivery-fresh-solver-proof.json` and
`delivery-fresh-false-evidence-proof.json` in the directory above.


### Review-fix validation: 2026-10-04

A fresh production web build served the reviewed stack at `87120d8b`. The local
API and worker executable sources matched that revision byte for byte. The
browser opened the collapsed tile, reused the retained seven-file Sentry skill,
selected `gpt-5.6-sol` with `xhigh` reasoning, and started conversion. Closing and
reopening the tile preserved the selection and continued progress polling.

The first conversion, job `213142d8-032a-4dfa-ab27-44250ff77136`, retained no task.
Its only candidate failed Oracle with four zero scores and no Harbor exception.
The generated verifier ran probes as UID 65534, but its copied tracer and candidate
fixture directories had mode 0700. An offline diagnostic reproduced that child's
inability to read those directories using Docker copy, matching Harbor's upload
semantics. This explains the missing call traces; the failed candidate and receipt
remain unchanged. When diagnosing a generated grader, check copied file modes,
subprocess identity, imports and captured events before interpreting a zero score.
A macOS bind mount does not necessarily reproduce Docker copy permissions.

The browser started a second automatic conversion of the same skill snapshot,
without editing either candidate. Job `cf203d68-90dd-4c08-b931-f9728286d2fd` used
one attempt and retained private task `9f603153-05e5-492d-ac7a-9233b37dd6ea`, with
digest `sha256:8d6c1d6e8f3f995c21b77ea3a4780a1d4791c5403f5da81622f259aeec902ae9`.
Oracle scored one and NOP zero in all four dimensions, without exceptions. These
are two separate conversions, not a successful retry of the rejected candidate.

A browser-launched real Harbor trial, `e16d851d-dd96-4f37-a74c-cda54594f27f`, ran
Codex 0.160.0 with `gpt-5.6-sol` and `high` reasoning against the real python-dotenv
PR snapshots. Its probe used both public readers, passed the plain, empty and
single-quote controls, and reproduced the trailing-backslash defect. The trajectory
records `pytest -q tests/test_main.py -q` completing at 100%, with one skip;
this was the focused project suite, not a fresh full-suite run. Controls, defect
reproduction and repository preservation scored one. Report traceability scored
0.9 because the generated provenance regex missed the report's accurate phrase
“inherited from the parent.” The report, task bytes and score remain unchanged.

The browser opened the retained report and verifier diagnostics, listed the
executable probe, and appended the exact task version to the existing private
benchmark. Owner reads passed; another contributor's task, generation, benchmark,
trial, artifacts and run-folder reads returned 404. The creator credential directory
and solver run directory were removed after their required artifacts were retained.
No owned Harbor containers, networks or volumes remained. Security approval is
still absent.

An offline fabricated-observation control submitted Oracle's report and a probe
that wrote files directly without calling dotenv. Real Harbor returned zero in all
four dimensions, without an exception or task digest change. This checks rejection
of invented observations; it does not establish resistance to hostile verifier or
probe code, whose isolation requirements are described above.

The browser also previewed the user-supplied public GitHub code-review repository
as a 50-file snapshot. Editing its URL cleared the old preview and source selection.
The real ZIP API accepted the original seven-file archive with the same bundle
digest. Browser ZIP upload could not be exercised because the Chrome extension
refused local-file access; that acceptance step remains unverified.

Evidence stays outside Git in
`~/.cache/skill2env/local-browser-functional-20261002/babysit-20261004/`, including
`fresh-conversion-rejected-proof.json`, `rejected-verifier-permission-diagnostic.json`,
`fresh-regeneration-creator-proof.json`, `fresh-regeneration-solver-proof.json`,
`fresh-solver-verifier-details.json`, `fresh-regeneration-false-evidence-proof.json`
and `fresh-owned-harbor-cleanup.json`. These runs used local Docker and local test
storage. They establish neither hosted execution, sharing approval nor an A/B
comparison of skill benefit.

### Task-tool pagination validation: 2026-10-06

The tool was rebased onto main after #688 merged. History now retains the API's
page metadata and offers Load more conversions after the newest 50 records.
Polling includes active conversions on every loaded page while the tile is closed.
A failed next-page request keeps the earlier records visible for retry.

Two rendered pagination regressions failed before the fix and passed afterward.
The six affected web test files passed 51 tests; TypeScript and touched ESLint
passed. A browser at port 3007 used an isolated copy of the local test database.
Its first page held 50 explicitly labelled synthetic failed records; Load more
exposed three older retained conversions, including the two real private tasks.
Reusing the retained seven-file code-review source and closing/reopening the tile
preserved both the source selection and loaded history. No conversion, model call
or solver trial ran during this UI check. Earlier execution evidence above remains
dated; hosted execution and browser ZIP upload remain unverified.

Receipts are in `~/.cache/skill2env/`: `689-pagination-red.log`,
`689-pagination-green.log`, `689-web-validation.log`, `689-types.log`,
`689-eslint.log`, and `689-browser-validation.json`.

### Ordinary-runner source-build checks: 2026-10-06

Conversion now defaults to the configured ordinary Batch runner image, with
phase overrides optional. PostgreSQL worker tests exercise both phases through
their separate image policies, without a cloud launch. Exact validated private
source tasks now pass standalone and grouped GCP admission; missing runtime
evidence still requires revalidation and sharing approval remains separate.

Four real Docker checks built role images, started the built Harbor environment
and exercised the offline-network controls. A copy of the retained local plugin
python-dotenv task then ran through GE's source builder: Oracle scored one and
NOP zero in all four dimensions, with no Harbor exception. Only GE build metadata
was added to that copy; this was not a fresh automatic conversion or real solver
trial. The original task was preserved. Receipts are retained under
`~/.cache/skill2env/ordinary-runner-project-20261006/`. Hosted conversion and solver
acceptance remain pending, as does the app's explicit target project/commit input.

On 2026-10-07 UTC, GE's source builder also ran a fresh Codex trial against a manually adapted copy of that python-dotenv task. The reproduction, controls and report-structure metrics each scored 1; project preservation scored 0 because installation added packaging/build files, while retained original files remained unchanged. Codex ended with a provider safety refusal. This failed trial is retained as evidence; it does not establish hosted acceptance or a fresh automatic conversion.

### Private creation correction: 2026-10-07 UTC

Saving a private draft no longer requires Oracle/NOP trials or a solver score.
Its receipt records structural checks with runtime validation false. The owner
can request a first ordinary Docker or GCP trial; publication remains separate.
Shared starting files may appear in both task image contexts while saving.
Requested validation retains the grading-copy check, and credential/provenance
checks still apply during creation.

A local retention check reused the existing python-dotenv code-review task,
preserved its two Dockerfiles and byte-identical 42-file project archive, and
stored no fabricated Harbor reward. Evidence is under
`~/.cache/skill2env/private-creation-20261007/real-task-v4/receipt.json`. This was
existing-task packaging, without fresh authoring, credentials, model calls or
cloud jobs. Extra authoring-image deployment requirements remain unresolved;
this check does not establish a working hosted creation flow.
