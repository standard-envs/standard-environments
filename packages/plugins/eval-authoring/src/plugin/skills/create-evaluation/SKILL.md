---
name: create-evaluation
description: Guide a user through building a reproducible Harbor evaluation from source plugins and a concrete target, testing the environment and outputs, and importing it into General Environments.
---

# Build a General Environments evaluation

Work iteratively with the user to turn a concrete workflow into runnable Harbor tasks.
Read the target repository's rules and current GE/Harbor contracts before scaffolding; record the agreed specification and progress in the user's durable project notes.

## Define the experiment

Identify the target artifact or behavior, audience, permitted changes and evidence that would demonstrate success.
Separate implementation checks from the judgment the experiment needs: deterministic checks, a declared grading method, or later human preference.
Confirm the user's trial budget and who will run the wider comparison; never turn an illustrative model count into launch authority.

Inspect each source's actual skill entrypoints, references, workflow stages, dependencies and license notices.
Lock immutable revisions and selected file hashes; keep original sources separate from adaptations.
Record genre limits, approval substitutions, missing dependencies and any change to reviewer routing or scheduling.

Freeze identical target inputs for comparable tasks, including their assets and available data.
Capture source identity and hashes, remove credentials/account state and preserve private material until its owner approves release.
Define output paths, formats and the reader's review experience before writing task instructions.

## Check the deployed platform contract

Start with GE's existing repository import, task, grading and artifact contracts.
An experiment that fits them needs a task repository, not application changes; the existing scored Code Review example follows this path.
Record which GE release supports the required behavior before scaffolding or importing.

Separate repository contents from platform features in the specification and README.
A `ge.toml` and committed task folders supply importable evals; Dockerfiles, source pins and verifiers supply their execution behavior.
They cannot install a new scoring policy, review interface or persistent feedback API in GE.

The Prose example uses the existing importer and Harbor runner, plus GE's human-preference mode and rendered revision/comments support.
Its technical integrity rewards must not become numeric writing-quality scores on an older deployment.
Check those capabilities before importing or running it; do not infer them from a successful file import.

If a requested behavior is unsupported, name that specific gap and document its platform prerequisite before extending GE.
A new framework, CLI, model or target alone is not a reason for task-specific application code.

## Build the tasks

Use `ge task init <name>` for the current GE scaffold, then follow the pinned Harbor single-step or multistep contract as the workflow requires.
A framework's specialist roles are internal steps of one task, not separate experimental task identities.
Use fresh role contexts over a frozen round input when the source requires reviewers; a shared filesystem is not enforced review isolation.
Keep launch-selected harness/model configuration out of task-specific hard-coded providers.

Commit generated task recipes when Settings repository import is required; the current importer reads committed folders and does not execute `[generate].command`.
Fetch source dependencies at image build using pinned revisions, verified bytes and the current approved-image/build-network contract.
Do not vendor entire upstream repositories or silently follow moving branches.

Write a deterministic generator and pipeline digest covering inputs, prompts, pins, verifier and output contracts.
Use ge.toml v1 with `[generate] command/output`, `[pipeline] digest_command` and `[prompts]` for the actual editable files.
Do not declare build-fetched upstream files as editable prompt mirrors without an implementation that keeps them in sync.

Declare every retained output through Harbor artifacts, especially for separate verifier environments.
Keep validators and reference answers outside the agent workspace when their confidentiality is required.
An oracle proves that the output contract can pass; nop must fail it, and neither result demonstrates editorial quality or cross-harness support.

For human-preference experiments, use the supported `metadata.ge.evaluation_mode = "human_preference"` contract and explicit technical output integrity.
Never report a structural pass as writing quality or convert a missing grade into zero quality.
The writing example uses complete HTML, structured changes/provenance, persistent comments and no LLM editorial judge.

## Test one complete path

Build the environment and inspect the target inside it before expanding the task set.
Run oracle/nop serially and retain actual commands, outputs and task versions.
`ge task validate <task> --skip-quality` is a partial validation with the LLM authoring-quality check skipped; name that skip accurately.
Confirm source hash failures, malformed outputs, missing assets and iteration stopping behavior with focused checks.

Run only the user-authorized number of real-agent smoke trials through the intended platform lane.
Open the retained result in GE and verify the actual output, data parity, access permissions and any persistent feedback after reload.
Passing local tests or opening a responsive page does not replace this workflow proof.

## Publish through the existing paths

For CLI upload, authenticate with `ge auth --url <site>/api/ge`, then `ge push <task-folders>` and select the owned versions in My Tasks when creating a custom benchmark.
For isolated `dev_header` authoring, set `GE_IDENTITY__DEFAULT_TASK_VISIBILITY=private` in that stack's `.env` before starting API/worker and pushing; OIDC defaults private. This affects new versions only; narrow existing dev versions through authenticated `PATCH /tasks/<task_id>/visibility` with `{"visibility":"private"}`.
Use `ge push --trust` only when its current local nop/oracle receipt requirements are satisfied; trust attests that declared gate, not human preference.
For repository import, commit generated recipes and ge.toml on the default branch, connect the repository in Settings → Repositories, choose Import evals for its eval set, and verify every expected task imported from the intended commit.
Confirm the GE GitHub App already has access to a private repository; ask the user to grant missing access rather than changing GitHub permissions silently.
These are alternative publication paths, not an imaginary `ge benchmark push` command.

Retain task/source/baseline/configuration identity, costs, tokens, time and untested combinations in the evidence record.
Do not rerun successful agents to repair downstream presentation or grading when retained evidence can be reused.
Prepare public-ready fixtures, provenance and README instructions after acceptance; do not publish or send material without the user's authorization.

## Resume without guessing

After each checkpoint, update completed work, evidence paths, remaining problems and the exact next action in the durable plan.
Separate implemented code, local checks, platform trials, review, merge and deployment status.
Keep the user's later corrections in the specification and explain any necessary departure before extending it.
