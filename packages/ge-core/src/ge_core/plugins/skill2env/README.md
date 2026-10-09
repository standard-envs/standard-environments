# Skill2Env in My Tasks

Skill2Env converts an external agent skill into a Harbor task: an instruction,
project or other working environment, verifier, rubric, and reference solution.
Harbor then runs an agent against that task and grades its output.

The [OKF walkthrough](../../../../../../okf/architectures/skill2env-authoring.md#what-the-tool-does)
explains the inputs, Dockerfile authoring, validation and saved portfolio task.
The app accepts a public GitHub project at an exact commit.

The converter is based on [NVIDIA Research's Skill2Env](https://github.com/NVlabs/Skill2Env),
pinned to `3fe416cecfeb1ac1d62bd1b5e799f8f248c5ba91`. NVIDIA's Apache-2.0 license
and notices remain in [_upstream](./_upstream/). Imported skills and project assets
retain their own licenses. The [paper](https://github.com/NVlabs/Skill2Env/blob/main/paper/Skill2Env_arXiv.pdf)
describes the generation pipeline, Oracle/NOP controls, and manually reviewed S2EBench.


Implementation, lifecycle, API, security, operator configuration and all dated
validation evidence live in the [single OKF specification](../../../../../../okf/architectures/skill2env-authoring.md).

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
[architecture and enablement requirements](../../../../../../okf/architectures/skill2env-authoring.md).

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

The world and separate grader recipes are authored for the selected task and
built on the execution host. See [project packaging](../../../../../../okf/architectures/skill2env-authoring.md#inputs-and-pinned-projects)
for acquisition limits, Git preservation, receipts and artifact capture.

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
`GE_SKILL2ENV__CODEX_IMAGE` is an optional override. Reuse the
[`GE_GCPBATCH__EGRESS_SIDECAR_IMAGE`](../../../../../../okf/architectures/skill2env-authoring.md#local-conversion-lifecycle)
digest locally. Startup tests native command isolation before mounting a usable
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

For a public repository, use the app's project URL, target commit, comparison
commit and assignment fields described above. For an archive-based fixture, place
a target brief and project assets alongside the skill's references and assets
in a private ZIP source bundle. Reference the brief from `SKILL.md`, recording
that local addition and the original skill hash. There is no separate PR-to-task
form that discovers or verifies those snapshots automatically.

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


## Validation evidence

Creation, Oracle/NOP controls, real solver execution, manual repairs and hosted
acceptance are separate results. The [dated evidence](../../../../../../okf/architectures/skill2env-authoring.md#local-validation-evidence)
records the original tasks, revisions, scores and failures. Hosted conversion and
solver acceptance remain pending. A repaired grader replay does not establish
a fresh automatic full-score conversion.
