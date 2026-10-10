---
type: architecture
title: "Skill2Env private task conversion"
description: "External skill intake, isolated NVIDIA conversion, exact-version runtime receipts, and private portfolio history."
status: draft
tags: [skill2env, authoring, harbor, security, portfolio]
sources:
  - resource: "https://github.com/NVlabs/Skill2Env/tree/3fe416cecfeb1ac1d62bd1b5e799f8f248c5ba91"
  - resource: "packages/ge-core/src/ge_core/plugins/skill2env/engine.py"
  - resource: "services/api/src/ge_api/services/skill2env.py"
  - resource: "packages/ge-core/src/ge_core/plugins/skill2env/runtime.py"
verified:
  by: "claude/self-service-api-keys"
  at: "2026-10-09T01:30:00Z"
  details: "Per-user upload slots (2026-10-09): the ZIP-limits passage adds the per-owner upload slot."
  method: "Per-user upload slots (2026-10-09): read the ZIP-limits sentence against deps.upload_slot and the upload route. The rest of the note was not re-read. Earlier: Test timeouts (2026-10-08): read the deletion-cap and sharing-selection sentences against the two tests; both still assert the 200-run cap and selection past offset 1,000. Earlier: Scoped acceptance update: read the added evidence passages against the retained repair integrity, source-builder journals, Harbor result and grader diagnostics. The repaired task builds and its four public tests pass in the world container; a real Codex trial completes with six mixed rewards and separate grading, without Oracle/NOP first. The original failed task and trial remain unchanged, both builders and job credential copies are cleaned, and the native login is unchanged. This verifies local execution of a manual task repair, not fresh automatic repair, full-score quality, browser completion or hosted acceptance."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/security-threat-model.md"
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/temporal-orchestration.md"
  - "okf/datasets/custom-benchmarks.md"
  - "okf/architectures/ui-lab-consoles.md"
depends_on:
  - "okf/architectures/content-addressed-storage.md"
implements: []
supersedes: []
covers:
  - "packages/ge-core/src/ge_core/plugins/**"
  - "services/api/src/ge_api/plugins/**"
  - "services/api/src/ge_api/db/tables/skill2env.py"
  - "services/api/src/ge_api/services/skill2env.py"
  - "services/api/src/ge_api/routers/skill2env.py"
  - "services/api/src/ge_api/skill2env_schemas.py"
  - "services/api/src/ge_api/services/owned_run_deletion.py"
  - "services/api/src/ge_api/routers/owned_run_deletion.py"
  - "services/api/migrations/versions/20261001_skill2env.py"
  - "web/src/components/skill2env-*.tsx"
  - "web/src/data/skill2env-client.ts"
---

# Skill2Env private task conversion

## What the tool does

Skill2Env uses a creator agent to turn a skill into a runnable Harbor task. The
skill supplies the workflow and standards. The task supplies a concrete project
or other starting material, an assignment, and a grader. GE adapts
[NVIDIA Research's Skill2Env](https://github.com/NVlabs/Skill2Env) and retains its
license and attribution.

Local Docker conversions and real solver trials have been exercised; the
[README's dated evidence](../../packages/ge-core/src/ge_core/plugins/skill2env/README.md)
records the projects, commits, scores and limitations. Hosted GCP conversion
still needs live acceptance. Passing unit tests does not establish that path.
An exact generated-task creation or validation receipt permits owner execution
on Docker and GCP Batch. The task remains private and draft; execution does not approve
sharing. Edited versions require revalidation.

## Inputs and pinned projects

The GE form currently takes a skill, a saved Codex login, and generation options.
A skill can be one Markdown file or a folder with supporting files. A GitHub
skill is frozen at a commit. That commit identifies the **skill's source**, not
the project the solver will work on.

The optional **Use a project at a commit** section accepts a public GitHub
repository URL, full target SHA, optional full comparison SHA, and assignment.
These fields live in `GenerationOptions`, the generation's existing JSONB options,
and the frozen `GenerationInput` inside its ordinary job submission. No migration
or new runner image setting is required. Older option dictionaries normalize
through the current model before idempotency comparison, so existing retries
remain valid. A different project, SHA or assignment cannot reuse a request key.

For example, choose `https://github.com/theskumar/python-dotenv`, target
`2592a17ebc2ac1381aa30c48d7ff2005cc8be5f6` and comparison
`751f8c148222e58aa173c83c4e5e6cfccb2cc124`, then assign a review of that actual
diff with file/line evidence and reproductions. The
[package walkthrough](../../packages/ge-core/src/ge_core/plugins/skill2env/README.md#use-a-real-project)
gives the form inputs, generated Dockerfiles and first-trial steps.

Both Docker and GCP authoring call the same engine. Before native inference,
trusted Git acquisition fetches the exact objects through generation egress
into a 128 MiB/20,000-inode container tmpfs,
without mounting the model login or running repository setup. Planning and every
creator attempt receive independent copies of the snapshot and the same
assignment. The creator cannot replace the supplied checkout with invented
starting material. A source failure stops conversion before planning.

The candidate keeps the initial checkout under `environment/project`, including
Git objects, public tests and license files. Its world Dockerfile copies that
tree to `/workspace/project`; the separate grader owns private answers and checks.
Regular-file CAS transport uses `core.symlinks=false`: link blobs remain files,
and the world Dockerfile persists `core.symlinks=true` before restoring links
inside its container. The engine checks
source bytes, executable modes and original objects/refs before retention.
Git configuration, hooks and attributes are bound too; only `.git/index`,
`.git/logs/**`, `ORIG_HEAD` and `FETCH_HEAD` are mutable bookkeeping.

The creation receipt records the requested repository, both commits, assignment,
checkout representation and original snapshot's shared-CAS digest. Conversion
history shows the selected target; `project-input.json` accompanies the retained
task. Hash-named inputs stay in the shared CAS on hosted runs. Creation remains
private without solver or quality scores. For every creation the validation
phase builds the world through the ordinary source builder, then runs an
offline, credential-free probe through the image’s `/bin/sh` without host mounts.
The identity probe runs for tasks with or without a project. For supplied projects,
Git enumeration must succeed before link checks. Its Git checks require the
selected HEAD, unchanged tracked source/modes, an index matching the target and
reachable objects from both supplied commits within the acquired shallow history,
and an available comparison diff when supplied. Connectivity verifies object presence,
not blob integrity. Link-bearing targets must keep effective symlink support for later
solver checkouts; unset true defaults remain valid. Untracked installation outputs are
allowed. These checks use the authored image’s tools, which can forge their output.
Host snapshot binding includes Git configuration, hooks and attributes; an authored
Dockerfile can change those inside the image. These checks provide runtime
compatibility evidence, not hostile-image attestation or sharing approval; sharing still requires the separate security review.
Harbor's configured execution override is preserved. With no override, the host
uses the built image's safe user/group setting; unusual image names normalize to
numeric IDs only after confirming unchanged UID, GID and supplementary groups.
Framed probe and image-inspect values tolerate Docker and container warnings;
those diagnostics remain in the build journal. This covers inherited and ARG-selected
defaults without a Dockerfile parser. The grader
still builds at ordinary trial time. The receipt roots the build journal and
original snapshot for referenced-only sync and purge. Every generation keeps its
receipt and build journal, including intermediate revalidations after the current
receipt changes; non-project receipts use `world_identity` rather than `project_world`.
Collection excludes the live checkout and any recursive ancestor such as `/workspace`.

This initial project path supports public GitHub only. Acquired snapshots,
including Git objects and directories, must fit 64 MiB and 5,000 entries before
planning starts. The remaining half of the 128 MiB/10,000-entry task budget is
available for authored recipes, tests, solution and metadata. An admitted project
does not guarantee conversion: the completed task must still fit the total cap.
Both target and comparison revisions are checked for submodules, LFS pointers and
links incompatible with the grader archive. Absolute links and links escaping the
archive root fail; relative links within that root remain supported. Acquisition
copies the admitted target to host output only after checking its full tree budget.
A fetch or temporary checkout exceeding the tmpfs cap fails before planning.
Missing commits also fail visibly.
Existing requests without a project retain planner-selected starting material.
The separate local plugin uses `--project <checkout>` and `--revision <commit>`;
it resolves a local Git revision, archives tracked files and excludes working
tree edits. The app does not yet upload local project archives or authenticate
private GitHub repositories.

## How a conversion becomes a task

1. **Snapshot the skill.** GE retains the selected skill and its supporting files
   without running them during intake.
2. **Acquire the supplied project and plan.** If supplied, the execution host
   freezes the requested project commits first. The planner reads the skill, selects a workflow and
   recommends concrete starting material. One skill can produce up to eight
   task variants; set the task limit to one for a small exploratory conversion.
3. **Define the task.** The task contains instructions, starting project files,
   an agent/world Dockerfile, a separate grader Dockerfile, a verifier and a
   reference solution. The creator assists with these definitions; the owner
   can inspect and edit them. Neither task image is a platform runner image.
4. **Save the private draft.** GE checks the file layout and Harbor schema, pins
   image dependencies and retains the exact bytes. Creation does not build or
   run the task, require an Oracle/NOP score, or claim runtime validation.
5. **Choose a trial.** The owner can run the task or add it to a private custom
   benchmark. The selected Docker or GCP runner builds both task images on
   demand. Explicit revalidation runs Oracle/NOP; a solver trial uses the
   chosen agent. Each result belongs to the retained task version.

A typical generated task has this layout:

```text
task/
  instruction.md
  task.toml
  environment/
    Dockerfile          # agent/world image
    project/            # bundled starting project
  tests/
    Dockerfile          # separate grader image
    test.sh
    ...                 # verifier and private reference data
  solution/
    solve.sh
```

The creator places the project in the environment build context and writes the
Dockerfile to copy it into the solver's workspace and install its dependencies.
The grader gets the retained solver outputs through Harbor's artifact contract;
private answers stay in the grader. Conversion creates these files once. Later
trials execute the retained task version rather than regenerate it. Private saving
permits shared starting files in the agent and grader contexts. The grading-copy
check remains part of requested validation; saving grants no grading approval.

Oracle/NOP prove setup and grading controls. They do not prove review quality,
real-agent success or a benefit from supplying the skill. Those claims require
real solver evidence against the unchanged task. The generated task uses the
normal Harbor environment and grader contract; the conversion host is the
machine that authors and validates that task.

## Enablement and background checks

The stack operator enables the tool with this line in the stack's `.env`, then
restarts the API and worker:

```dotenv
GE_SKILL2ENV__ENABLED=true
```

This is the feature switch. Backend images and runtime configuration belong to
[local setup](../../packages/ge-core/src/ge_core/plugins/skill2env/README.md#local-conversion)
and the [hosted runtime](../../infra/gcpbatch/skill2env-runtime.md).

The worker checks creation-runner readiness only for a job waiting for admission
on that tool's selected backend. An idle tool makes no readiness probe. Active
conversion status checks collect progress and completion; closing the tile does
not cancel that work. See [worker integration](skill2env-09.md).

## Implementation details and retained validation history

My Tasks includes a collapsed Skill2Env tile. Clicking it opens the conversion
form for public GitHub URLs, ZIP uploads, and a
searchable SkillHub source index fetched from GitHub and cached for ten minutes.
The catalog and collection license assets are not bundled in GE; only a selected
skill and its original license assets are downloaded at the index commit.
The form mounts its queries on first opening; closing preserves its inputs and
keeps active conversion polling mounted without cancelling server jobs.
Discovery refreshes independently of the pinned converter version. Search matches
skill names, paths, and source repositories; descriptions load on selection.
Intake reads content without
executing it, pins GitHub to an immutable commit, and stores each selectable
skill separately. ZIP limits are 32 MiB compressed, 128 MiB expanded, and 10,000
entries; links, special files, encrypted entries, duplicate paths, and traversal
are refused. An upload also holds one of its owner's two upload slots while it streams (HTTP 429 past that). Skill licenses and attribution survive the snapshot.
Downloads and ZIP extraction stream to bounded temporary files; inventory also
counts long text lines in chunks. YAML frontmatter uses the same delimiters as
upstream, with aliases and anchors rejected before upstream parsing. GitHub
rate limits, missing repositories, and network failures return actionable errors.

The converter vendors NVIDIA Research's Skill2Env at the revision above under
Apache-2.0, preserving its planner workflow, axis sampler, creator retry behavior,
static checker, and Oracle/NOP acceptance. The modified generator accepts trusted
container isolation arguments. The bundle adapter counts lines in bounded chunks
while preserving byte digests. The UI credits NVIDIA Research and links upstream;
SkillHub sources retain their original licenses instead of inheriting NVIDIA's.

The shared planner/creator brief renders the supplied assignment as escaped task data;
it cannot override the host role, output contract or credential rules.

The adapted creator prompt requires regular task files, necessary distribution
metadata, pinned dependencies, precreated artifact directories, and explicit
control-case requirements when they affect reward. Retained project tests require
their fixture dependencies and declared extras, plus an offline collection check
in the image build. Collection does not require a defective candidate's tests to pass.
Unexpected verifier failures
must terminate without a reward; invalid solver deliverables can still score zero.
Normal SystemExit must not be caught as a verifier failure.
Replay requirements must accommodate defect-presence assertions that fail after
repair, or explicitly require observation probes that exit normally on both versions.
Independent replay must match the declared public readers and modes; an
interpolating reader cannot silently be compared with a non-interpolating oracle.
These are authoring instructions; strict intake and Harbor runs enforce acceptance.

A conversion uses the owner's saved native Codex credential and its live model
catalog. The default is `gpt-5.6-sol` with `xhigh` reasoning; an unavailable default
model is refused. The planner chooses up to eight workflows, optionally capped by the
owner. At most four creators run concurrently. One active conversion per owner
is admitted under the owner lock, with idempotency for uncertain HTTP responses.

Skill2Env is bundled in `ge-core` under `ge_core.plugins.skill2env`. The core
registry declares its kind, environment, runner and NVIDIA source; the platform
registry binds preparation, progress, credential rotation and completion handlers.
The shared worker dispatches those handlers by job kind without importing the
conversion implementation. Default worker kinds and active native-auth exclusions
come from the core registrations. Missing platform handlers refuse a registered
creation job rather than falling through to ordinary Harbor ingestion.
Conversion defaults to the configured ordinary GCP Batch runner image. Batch
overrides its entrypoint to start `ge_core.plugins.skill2env.runtime` through the
common bootstrap; each phase still receives the launching worker's wheels from
shared CAS. Optional phase image overrides retain their own converter entrypoint
and signed publication checks. The runner image hosts the build tools; task
agent/world and grader images are built on demand from the retained Dockerfiles.
The same source builder builds the bundled authoring helper when no Codex image
override is provided. Only its trusted Dockerfile and two npm manifests enter that
build context; the image remains alive throughout authoring and is cleaned afterward.

The existing durable worker workflow handles admission, cancellation, restart,
and terminalization. A generation Batch VM runs creator containers without a
Docker socket, using a reviewed egress allowlist and resource limits. A Codex
permission profile denies command access to native login state and disables approval
escalation. A fake-login startup probe refuses hosts that cannot enforce the policy;
placing auth outside the writable workspace alone does not deny reads.
Rotated login state returns only through
Secret Manager and a vault compare-and-swap. Generation must terminate and clear
its secret before a fresh validation VM starts without a user login. Both phases
default to the ordinary runner account; existing phase-account overrides remain
optional and shared accounts do not assert phase-scoped IAM.
Malformed, too-short, or foreign-account rotation never replaces saved auth or
blocks terminal cleanup. The native refresh sweep excludes credentials attached
to active conversions. Reconciliation retains foreign deployment jobs and secrets.
Validation receives no model credential. Hosted IAM restrictions on validation
receipt writes remain a live deployment acceptance check.

The packaging phase freezes public image dependencies and records structural
creation checks without starting Harbor. Task agent, verifier and environment
networks are denied. Already-pinned OCI manifests are fetched with Buildx and
hashed against their pins. Default build egress includes Docker's registry,
authentication and delivery hosts. Explicit revalidation uses GE's source builder
through Harbor and requires Oracle to pass and NOP to earn zero. Only that run
sets runtime validation; a structural creation receipt contains no trial rewards.
Successful siblings survive failures; structurally rejected candidates do not
mint tasks.
Source snapshots, validated request/options documents, and result manifests are
retained contracts. The source manifest has a promoted digest column for CAS GC.

Imported tasks start as owned private drafts. An exact creation receipt or a
runtime-validation receipt permits that version's first Docker or GCP Batch trial;
neither constitutes security approval. Direct and grouped admission retain the task's pinned base images and
explicit build-network policy.
Admission batches lineage lookup once and checks each task ID and digest against
both trusted receipt references; a receipt for an older version is refused. Owners
can run the task, edit it, or append it to an owned custom benchmark. Edits and
forks inherit generated lineage but invalidate runtime validation. Revalidation
uses the exact edited archive without a credential or generation phase.

Sharing records a pending request for one exact task version. Selected trial IDs
default to empty. The database blocks direct publication, accepted state, and
TaskShare writes until an explicit security approval exists, including generated
successors and forks. V1 has request/withdrawal APIs and no approval UI. Publishing
a task cannot implicitly publish its earlier trials or transcripts.

Version history retains prior tasks and trials. An owner may preview and confirm
deletion of selected terminal runs; active runs, foreign runs, active regrade
inputs, and trial evidence selected for pending sharing are refused. Deletion
removes run-specific outputs and reward rows while keeping task CAS and audit
records. Purge progress commits per run so a later storage failure preserves the
audit and permits retry. Preview slots are bounded per owner; sharing and purge
lock trial jobs consistently. Old-version trials remain separate from the current
task's results. Deletion results remain visible until the history panel closes.

## Rollout evidence and remaining security work

The [Skill2Env README](../../packages/ge-core/src/ge_core/plugins/skill2env/README.md)
records the real-project validation procedure, grading limits, and local evidence.

Local validation on 2026-10-01 converted one installed code-review SKILL.md with the
real NVIDIA planner and creator; Harbor Oracle scored one and NOP scored zero.

The trusted importer retained those bytes as a private draft in a test portfolio;
repeat import and benchmark append were idempotent, and a different digest was refused.

Incorrect review anchors and impacts scored zero, but placeholder prose with correct
coded findings scored one; written explanation and remediation quality remain ungraded.

A real-project conversion used Harbor PR 6's reviewed commit and independently
confirmed later repair. Automatic generation rejected documentation symlinks;
a local task adaptation also corrected package installation, verifier error
propagation, and output-directory collection. The adapted task passed Oracle/NOP.
A native Codex solver with the original code-review skill found both confirmed
bugs and received full reward in four metrics, with no trial exception and an
unchanged task digest. Its control-matrix score was zero because the instruction
omitted the verifier's exact required cases. The README records the snapshots,
adaptations, result, and required contract clarification. This is local repaired-task
evidence; automatic conversion of that input and hosted portfolio execution remain unverified.

A smaller python-dotenv PR 662 fixture independently reproduces one remaining
round-trip defect; its verified parser-only repair makes all five checks pass.
The first generated task failed Oracle because the verifier caught SystemExit(0).
A fresh conversion after creator-guidance changes passed Oracle/NOP without manual
task edits and preserved all 21 source and test files. Its real Codex solver found
the defect and passed the existing suite, but all metrics scored zero because the
verifier silently required normal probe exit on repaired source. The submitted
probe asserted defect presence. A fabricated-evidence control also scored zero,
with no exception or task change. A third automatic conversion corrected the exit
contract, but its real solver exposed a second mismatch: the assignment allowed
get_key while independent replay used only non-interpolating dotenv_values.
Two metrics passed and three scored zero despite genuine parser evidence.
A new local version repairs only the private verifier and oracle. Oracle/NOP
passed, and the byte-identical original solver submission then passed all five
metrics. The original results remain retained; this version includes a manual
verifier repair. The README records the commits, API semantics, and limits.
A fresh native Codex trial on that corrected version passed all five metrics;
the original skill was read and the remaining parser defect was reproduced.
A fresh fabricated-evidence control scored zero in all five metrics. Both trials
had no exception, successful artifact collection, and unchanged canonical task
digest. Written review quality remains qualitatively inspected. The isolated
browser user has no saved Codex credential, so browser conversion and portfolio
launch remain unvalidated.

On 2026-10-02, a fresh conversion through the bundled plugin namespace required no
manual task edits and preserved all 21 python-dotenv source and test files. Oracle
passed all four metrics, NOP scored zero, and an actual native Codex solver using the
original installed Sentry skill passed all four. Its report and executable probes
reproduced the remaining parser defect. A fabricated-output control scored zero.
Both trials collected their outputs without exceptions and retained the same task
digest. The generated environment omitted `click`, so the full project suite could
not collect; the four passing metrics cover probe replay and grading, not that suite.

The registered platform handlers imported the exact result as a private draft in a
disposable test portfolio. Ownership, exact-version refusal, repeated import and
benchmark append were verified there. The locally rebuilt phase image started the
new runtime module with built wheels, without publication or a GCP launch. Browser
source preview and tile interactions passed on port 3004; the isolated browser user
still lacks a saved Codex credential. Normal browser conversion and standalone
portfolio execution remain unvalidated. The README links the local evidence and
distinguishes these checks from hosted enablement.

Hosted generation is disabled by default. On a configured Batch stack,
`GE_SKILL2ENV__ENABLED=true` uses its ordinary runner image and account. The
execution host builds the bundled authoring Dockerfile and pinned dependencies
through GE's source builder. The authoring image, phase images and phase accounts
are optional overrides; isolation policy version 1 is the default. Existing egress
and job admission requirements remain enforced. Unit and database tests are implementation evidence;
they do not certify VM isolation or deployed IAM. Enablement requires actual GCP
proof of metadata/private-network refusal, creator socket isolation, credential
cleanup and rotation, credential-free validation, cancellation, crash recovery,
and an Oracle-pass/NOP-zero task that runs from its private portfolio entry.

Later local checks on 2026-10-02 used a fresh automatic task with pinned fixture
dependencies and offline test collection at build time. Its real Codex solver ran
228 project tests with one skip. Four metrics passed; traceability scored 0.75
because an attribution regex missed accurate wording. A valid fabricated-output
control scored zero in all five metrics. The original bytes and scores remain.

The isolated browser owner now has a saved native Codex credential in its local
file vault. A new conversion for that owner passed Oracle/NOP and imported as an
exact validated private draft. Local admission now passes its approved image pins
to GE's bounded source builder and persists them in the job's Harbor configuration.
Harness registry rows distinguish setup and inference hosts; an explicit offline
verifier retains its own phase policy. A browser-launched local Harbor trial
completed with all five metrics at 1, no exception, and the exact task digest
unchanged. The browser created a private benchmark and appended that version.
Owner reads succeeded; another contributor's task, benchmark and trial reads
returned 404. The Grades tab renders reported Harbor dimensions without inventing
an aggregate grade or platform criteria.

Native sandbox startup uses fake authentication to verify credential read denial
before mounting a usable credential. Actual Docker probes denied direct, symlink
and procfs auth reads; native inference and workspace writes succeeded. The local
proxy refused metadata, private addresses, unlisted hosts and direct bypasses.
Cloud validation is deferred to the infrastructure owners; local conversion and
Harbor trials need no cloud resources. Explicit `skill2env.backend=docker` routes
the normal conversion and revalidation APIs to a local runner with durable
process identities. Separate creator and validator processes retain the existing
intake, credential and exact-version acceptance checks. The creator login mount
is removed before validation. The default backend remains Batch; local execution
requires local storage and the local development environment. A normal browser
conversion completed after its worker was killed during creation: the replacement
adopted the same supervisor identity and the job retained one launch attempt.
Its creator credential directory was removed before validation. The fresh private
task passed Oracle/NOP and a browser-launched Codex 0.160.0 solver scored one in
all five verifier dimensions. The browser appended its exact version to the private
benchmark; foreign task, benchmark, trial and conversion reads returned 404.
Browser cancellation of a running revalidation removed its processes, containers,
build network and Compose resources before the terminal receipt, with no task
digest change or retained credential. Real Docker cleanup tests preserve another
job's resources. Hosted acceptance remains deferred.

A sandbox reduces exposure but does not neutralize prompt injection, native
credential misuse, supply-chain code, denial of service, or forged quality claims.
The isolation controls above address those boundaries. A later publication review
must independently inspect source provenance and license, build inputs and egress,
solution/verifier behavior, embedded secrets, unwanted executable payloads,
resource use, and selected trial disclosure. Passing quality checks never replaces
that review.
Local API instrumentation shares process state with submitted probes and has not
been proven tamper-resistant. Prefer trusted replay of data-only cases; executable
probes require isolation from private grader files and writable audit state.

The task tool derives its default model, effort and ZIP limit from the API.
Changing a GitHub URL clears the earlier preview and selection; switching source
kinds clears a retained ZIP. Native models with no effort restriction use the
converter's configured efforts. Restricted models use the intersection. The form
reconciles effort after a model or catalog change and submits the displayed value.
Retry persistence is best-effort: blocked storage leaves the frozen request and
idempotency key available in the mounted form, including through collapse/reopen.
Recovery across navigation requires working storage. See the scoped
[task-tool review validation](skill2env-12.md) for these UI checks.
A pending source preview disables history reuse so its late response cannot
replace a reused selection. UI regressions exercise configured defaults, an
oversized upload and preview completion before reuse.
After a saved login is replaced, the form polls while its model catalog reports
`listing` and keeps the selected skill. Polling stops when the catalog settles;
the owner can continue without reloading the page.
History loads 50 conversions per page and offers Load more conversions for older
records. Failed page loads retain the loaded history for retry. Polling includes
active conversions on every loaded page, even when the tile is collapsed.

Post-review browser revalidation ran the retained exact task locally with one
attempt and no credential binding. Oracle passed all five dimensions, NOP scored
zero, both had no exception, and task/archive digests stayed unchanged. Owned
Docker resources and the credential directory were absent after terminalization;
the foreign result read returned 404.

A fresh browser creator conversion then completed without manual task edits;
Oracle scored one and NOP zero in all four dimensions, without exceptions.
The production web build launched a real Codex trial on that new private task.
Its project suite recorded 228 passed, 1 skipped; three dimensions scored one and
review traceability scored 5/6 because the generated attribution regex missed
accurate wording. The original score and task bytes remain. A fabricated-observation
control scored zero in every dimension without an exception. The browser opened
the retained outputs and appended the exact version to the private benchmark.
Owner reads passed, foreign reads returned 404, and Docker resources and job
credential material were removed. The README identifies the retained proof files.


Fresh local validation on 2026-10-04 exercised the reviewed task-tool build. The
first automatic candidate failed Oracle and retained no task; Docker copy exposed
unreadable mode-0700 grader support directories for its UID-65534 probe. A second
conversion of the same source passed Oracle/NOP without candidate edits. Its real
Codex 0.160.0 trial reproduced the defect, passed the three controls and preserved
the repository. Traceability scored 0.9 because the generated regex missed accurate
parent-attribution wording; the original report and score remain. A fabricated-
observation control scored zero in all four dimensions. The browser inspected the
report and diagnostics and appended the exact private version to an owned benchmark.
Foreign reads returned 404, and owned Docker resources and credential material were
removed. GitHub preview clearing and the raw ZIP API were exercised; browser ZIP
upload was blocked by extension file access. The [dated README proof](../../packages/ge-core/src/ge_core/plugins/skill2env/README.md#review-fix-validation-2026-10-04)
records both conversions and the focused project-suite scope. These local checks
do not establish hosted execution, security approval or skill benefit.

A running worker does not reload Python modules after a Git update. If its start time precedes #756 and logs repeat `shared Batch phase admission`, restart it through the stack's normal worker lifecycle after accounting for active work. The corrected worker binds phase admission before its readiness probe; changing the feature flag cannot update an already imported module.

The default-authoring follow-up completed a fresh local creation without a
preconfigured creator image, then imported its actual CAS result through the
production portfolio and benchmark services on an isolated database. It retained
a generated Sentry-style fixture, not a user-selected real repository commit.
The task has separate agent and grader Dockerfiles and no runtime-validation
stamp. Its requested Harbor trial failed at an incorrect generated test-count
assertion before solver execution, producing no reward. The README records the
exact task digest and failed outcome. Hosted and browser acceptance remain pending.

## Supplied-project validation, 2026-10-07 UTC

The touched-surface gate passed 11,397 Python tests and 2,361 UI tests. A fresh python-dotenv conversion retained the original pinned checkout and authored both Dockerfiles. A real Codex/Harbor solver completed, but its generated grader rejected valid examples and hit Git ownership refusal in the separate container. A separately labelled manual grader correction scored the unchanged solver output fully; the original automatic result remains preserved. This establishes local execution and identifies draft rubric defects, rather than establishing automatic rubric quality or hosted acceptance. The package README records the exact jobs, task digest and evidence location.

The isolated browser accepted the public Sentry skill and exact project inputs, completed the durable conversion, showed the task in the private portfolio, and appended it to an owned benchmark through the UI. Creation job `7533a068-2558-4a24-8c9c-31359759632e` retained task `9dadf4b5-776a-40e3-9111-aea9cba89d28`; this second conversion used no manual candidate repair. The standalone trial submitted through that saved task's normal Run button failed under Codex 0.160.1 with missing bearer authentication despite a confirmed native-login handoff. Its live project artifact also failed CAS retention on Git symlinks. These failures remain recorded. The 0.160.0 comparison reproduced the same authentication failure. The generated world used a non-root solver without setting Harbor's `agent.user`, leaving its login upload owned by a different UID unreadable. Optional `agent_user` now reaches the authoritative task settings. For supplied projects, the host adds a fixed collection hook producing `/workspace/output/project.tar` with a top-level `project/` directory and retains regular output artifacts. The separate grader safely extracts within its own container; the host never extracts. The follow-up browser conversion and trial below exercise these settings.

Completion normalizes pre-deployment generation options through the same contract
as request replay, so missing new optional keys do not refuse an in-flight conversion.
The form requires a repository when any project detail is entered. Both refusals
were reproduced before their fixes. A real Git fixture also exercises acquisition
before planning, option propagation, provenance retention and substituted-source
refusal through `generate_candidates`.

A subsequent browser conversion retained task `51da6d82-06c6-4a91-8d73-5397e67afa8c`
without manual candidate edits. Its standalone Codex 0.160.1 trial first hit provider
capacity; an alternate GPT-6.1-Sol/high trial completed without a Harbor exception,
job `8a148b98-4bff-4bc2-af8f-333f14d17721`. Both task role images built and the
separate grader ran. All four draft rewards were zero: the solver reported no
introduced findings, while the rubric required a non-empty report. This disagreement
needs rubric review and does not prove benchmark quality. Postgres retained trial
`157818b2-9e04-4755-9000-350947014163`; local CAS retained the review, image-build
journals and actual checkout archive with the target HEAD and four Git symlinks.
The retained trial’s Grades view renders all four native Harbor rewards as 0.00,
with partial measurement and no aggregate or criterion detail.
Both attempts' credential copies were cleaned. The UI appended the exact task to
the owned private benchmark. The existing Local Docker evidence policy marks the
trials `verifier_isolation_unproven`, so they do not supply authoritative publication
evidence. Scrubbed downloads omit the compressed project archive; owned CAS retains
it. Hosted GCS persistence, VM execution and cleanup remain unverified. The README
names the exact receipts and digests.
