---
type: architecture
title: "Source Image Approval"
description: "How an on_demand task approves every external image it builds from by digest in task.toml, and how the builder refuses anything outside that table."
resource: "packages/ge-core/src/ge_core/harbor/source_approval.py"
tags:
  - architecture
  - source-builds
  - images
  - supply-chain
timestamp: "2026-12-26"
status: stable
sources:
  - "packages/ge-core/src/ge_core/harbor/source_approval.py"
  - "packages/ge-core/src/ge_core/harbor/source_client.py"
  - "services/api/src/ge_api/services/owner_trust.py"
  - "packages/ge-core/src/ge_core/gcp_batch/manifest.py"
  - "packages/ge-core/src/ge_core/gcp_batch/runner.py"
  - "packages/ge-core/src/ge_core/harbor/image_build.py"
verified:
  - by: "claude/storage-unreachable-503"
    at: "2026-10-12T09:05:46Z"
    details: "Task storage unreachable (PR 846 review, 2026-10-12): the trust receipt sentence says POST /tasks/{task_id}/trust answers 503 with the retry message and records nothing when the task store cannot be reached."
    method: "Read the sentence against owner_trust.trust_task (its admission_view under task_storage_reachable) and main._task_storage_unreachable; the owner-trust route test for the 503 passes. The rest of the note was not re-read."
    status: pass
  - by: "claude/storage-unreachable-503"
    at: "2026-10-12T04:34:30Z"
    details: "Attestation only (task storage unreachable, 2026-10-12): owner_trust.trust_task opens its admission view under task_storage_reachable, so an unreachable store answers 503; what the trust receipt records and requires is unchanged."
    method: "Read the trust-receipt sentence (POST /tasks/{task_id}/trust records the local gate's scores) against owner_trust.trust_task; test_trust_answers_503_when_task_storage_cannot_be_reached red then green."
    status: pass
  - by: "claude/batch-graded-in-place"
    at: "2026-10-12T00:51:35Z"
    details: "Attestation only: gcpbatch grades a task Harbor cannot regrade in place (new job column, sandbox kwarg and handle schema 6) instead of refusing it. Nothing this note describes changes."
    method: "Attestation only: searched the body for [[steps]], multi-step, shared mode, environment_mode, sandbox columns, environment_kwargs, regrade, grader phase and schema heads; its body names no steps, verifier mode, sandbox kwarg, regrade or handle schema. Not re-read otherwise."
    status: pass
  - by: codex/skill2env-hosted-acceptance
    at: "2026-10-10T15:49:08.548481+00:00"
    method: "Attestation only: manifest.py adds the GE_BATCH_SECRET_VERSION environment-name constant; payload and PhaseManifest schemas are unchanged. Searched this note's body for secret, credential, manifest and environment variable, and read the matching passages. None names the Batch secret environment transport; source-build and gateway contracts are unchanged. No whole-note verification."
    status: pass
  - by: "claude/skill-overlays"
    at: "2026-10-09T00:55:00Z"
    method: "Skill overlays (2026-10-08): read that sentence against PhaseManifest in gcp_batch/manifest.py and the agent manifest gcp_batch_runner writes; the rest of the note was not re-read. Earlier: Owner trust (2026-10-08): read the opening paragraph against owner_trust.trust_task and owner_trusted_tasks and the sandbox union; test_owner_trust.py covers before/after trust, exact digest and each refusal. The rest of the note was not re-read. Earlier: Scoped private-creation correction: read only the changed creation, receipt and execution passages against engine.py, both phase runtimes, TaskPostChecker, the importer and sandbox admission. The affected Skill2Env core/API/worker suite passes 1,445 checks with two deselected; seven-source-file mypy and Ruff pass. A local existing-task packaging check preserves the python-dotenv task recipes and its 42-file project archive, without trial rewards. Fresh authoring and hosted creation remain pending. Earlier evidence: Scoped private-source admission update: read the changed opening paragraph against sandbox._approved_sources and runtime_validated_tasks; direct/group receipt regressions failed before and pass after. Source pin and network approval remain required. No live GCP acceptance is claimed. Earlier evidence: Latest #678 review: read this note against approved_source_images and its shared Dockerfile parsers; offline approval now reads the explicit build policy and refuses leading RUN network flags other than none before builder allocation. Shell arguments, heredoc bodies and allowlist controls remain supported. The prior manifest, runner and backfill evidence below was not rerun. Moved from docs/source-image-approval.md (2026-10-03). Read against source_approval.py in full (digest pattern, exact match of declared and required aliases, BUILDKIT_SYNTAX, ONBUILD and remote ADD refusals, mirror digest check, the DENY-all source policy with CONVERT rules), manifest.py (source_build_protocol default 3) and runner.py (protocol 3 required for source tasks, source-image-approvals.json written). The readiness-sweep and backfill paragraphs were carried over without a re-read of dataset_images.py."
    details: "Skill overlays (2026-10-08): the phase manifest sentence now names skill_overlay_digests among what it freezes. Earlier: Owner trust (2026-10-08): the opening paragraph gains the author's trust receipt for contributed private versions, and says its gate document is an unverified attestation. Earlier: Review fix (2026-10-03): covers the path this note had under docs/, so ge-okf impact maps a file re-created there to this note. Docs folded into okf (2026-10-03): the legacy page becomes this note; text unchanged apart from the title."
    status: pass
stale_after: "2027-03-30T00:00:00Z"
related:
  - "okf/architectures/source-build-network.md"
  - "okf/runbooks/dataset-image-readiness.md"
  - "okf/architectures/two-vm-gcp-batch.md"
depends_on: []
covers:
  # This note's path before docs/ was folded in (2026-10-03); a file re-created there maps here.
  - "docs/source-image-approval.md"
implements: []
supersedes: []
---

# Source Image Approval

An `on_demand` task names every external image dependency in its immutable
`task.toml`. Publishing and accepting that task version approves those exact
digest references. Docker and GCP Batch also admit an owned private generated
task with a trusted creation or runtime-validation receipt for that exact task
ID and digest. Creation evidence binds the stored archive and originating job,
and grants no runtime-validation status. Missing or invalid evidence requires
revalidation before external work; edits and forks invalidate the receipt. This execution exception does not approve
publication or sharing. A contributed private, shared, collaborative or public-fork version is admitted the same
way, with no receipt, once it passes the server schema check: admission binds the exact digest,
the source approval and the isolated builder carry the safety, and it stops while the version holds
any wider visibility. Anyone authorized to run the version (`runnable_to`) may run it through the
isolated builder. A
trust receipt (`POST /tasks/{task_id}/trust`, `se push --trust`) records the author's local
gate scores (nop 0.0, oracle 1.0). Docker and GCP Batch use that receipt to authorize the
exact version's privileged separate verifier (`privileged_verifier_approved` in `owner_trust.py`).
Both `trust_task` and `privileged_verifier_approved` require `contributor_authored_lineage`, so
a fork descended from an unreviewed task by another contributor cannot mint or use a
`TaskOwnerTrust` receipt until accepted in review. If the task store is unreachable while
the route reads the version, it returns 503 "Can't reach task storage right now; retry in
a moment." before saving the receipt. An admin benchmark import both publishes and accepts: `benchmark_reference`
imports land accepted with no per-task review (principal decision, 2026-09-28).
Owner trust refuses either generated-origin mark. Generated versions use their own receipt checks.
An environment-image catalog row cannot approve or replace a dependency.

```toml
[metadata.ge]
image_policy = "on_demand"

[metadata.ge.source_images]
"alpine:3.22" = "docker.io/library/alpine@sha256:14358309a308569c32bdc37e2e0e9694be33a9d99e68afb0f5ff33cc1f695dce"
```

The example digest is an example of the required format; dataset owners must
inspect and review their chosen base. Keys must exactly match the selected
recipe closures (`FROM`, `COPY/ADD --from`, `RUN --mount=from`) and external
image-only services. Task-local recipe aliases do not belong in this table.
Scratch-only tasks declare an empty table. Missing, additional, mutable, and
invalid references are refused; `source_approval.approval_difference` names the
missing and the additional ones. Explicit shared bases are approved separately
in every consuming task version; matching alias strings do not confer trust.

Use a fully qualified registry/repository and an OCI digest. A tag beside the digest
(`<host>/<repo>:<tag>@sha256:<hex>`) is accepted and ignored, as `docker pull` ignores it:
`approved_source_images` returns the tagless `<repo>@sha256:<hex>`, which every build path
and BuildKit's source policy then use (2026-10-28). It parses every source recipe's
Dockerfile, so each async caller, `TaskImageBuilder`'s construction included, runs it in a
worker thread (2026-11-10). Async code makes a builder through `make_task_image_builder`,
which discards one finished after its caller was cancelled, since the constructor already
wrote a journal under the build state root. `TaskImageBuilder.build_recipe` also runs
`tool_proxied`, whose stage rewrite parses the recipe's Dockerfile, in a worker thread
that a cancel of the build waits for through `shielded_thread`, because the copy lands
in the builder's root, which `close()` removes (2026-11-20). An approved OCI
index binds all its architecture manifests; a recipe's platform still selects
the platform from that index. A regional mirror may change repository and host
only when it preserves the approved digest; foreign targets or unavailable digests
are refused before allocation. Placement and grader relocation preserve the
frozen reference. There is no mutable-tag fallback or source catalog lookup.

`GE_RUNNER__SOURCE_IMAGE_MIRRORS` maps an upstream registry host to an owned
repository prefix at admission, for individual and grouped Docker and GCP Batch
runs. The mapping preserves aliases, repository paths and approved digests;
invalid targets and host keys are refused, and equivalent Docker Hub host keys
must select the same prefix. Both environment and verifier closures use the
frozen mapping. Existing jobs retain their original selections.
Local Docker source builds retain operator credentials for configured mirror hosts
in their isolated Docker configuration; task-provided hosts cannot extend that scope.
Private GCP Batch mirrors require the runner's configured Artifact Registry host
and reader access; the mapping does not add authentication for other private hosts.
The deployed Docker Hub prefix is `us-east1-docker.pkg.dev/general-envs-poc-20260824/ge-source-mirror`.
This Artifact Registry remote repository caches requested upstream content and
serves subsequent pulls from GCP; it does not resolve a newer tag or approve a
new image. Its first request for uncached content still needs upstream access.
A remote repository fetches at most 9.9 GiB per upstream request, so a mirrored layer
above that is refused with HTTP 400 (job 0ab9480f's `cybench/cybench`, 2026-12-19).
`TaskImageBuilder.unmirror_oversized`, run before each build's own deadline starts, reads each
mirrored image's manifests once, for every platform in its index at the same time since a recipe may pin
any of them, and moves every alias of an image whose largest compressed layer exceeds
`MIRROR_LAYER_LIMIT` back to its approved upstream reference, with the same digest. It
then rebuilds the daemon's fetch allowlist and writes `mirror_skipped` to the build's
evidence. A manifest it cannot read, or a read that times out, keeps the mirror. The
upstream pull is anonymous, so Docker Hub's unauthenticated pull limit applies to it.

The phase manifest freezes task archive digests, the skill overlays its agent injects
(`skill_overlay_digests`), and selected image references.
The VM validates those mappings against each materialized task before staging
images. Its output includes `source-image-approvals.json`; build JSONL receipts
include approved dependency images and resulting local image identities.
A [hosted team](two-vm-gcp-batch.md#hosted-team-operator) also stages its verifier's
approved images on the VM's own daemon, where the operator builds the verifier.

Without a leading syntax directive, the builder uses the Dockerfile frontend
bundled in the platform's pinned BuildKit image. A leading `# syntax=` frontend
is a separate required `metadata.ge.source_images` dependency, even when its
reference matches a task-local recipe alias. Approve its fully qualified immutable
digest; the builder selects that approved digest through `BUILDKIT_SYNTAX` without
rewriting the Dockerfile. Task-supplied `BUILDKIT_SYNTAX` overrides, recipe `ONBUILD`
declarations, and remote HTTP/Git `ADD` sources remain unsupported.
BuildKit's source policy denies all sources except local context, approved image
digests, and task-generated OCI layout digests. Hidden dependencies inherited
from a base are denied unless their alias is already a parsed dependency of
another recipe or image-only service in this task. Those approved aliases are
converted to the frozen digest at the source-policy boundary, without replacing
internal build stages with the same name. Additional mappings solely for hidden
inherited dependencies are not supported. A runtime refusal is a task build
error, not a scored zero.

Org-level dataset readiness checks accepted source versions that are current or
pinned by any canonical dataset publication. Superseded unpinned versions and
unaccepted source drafts do not block that sweep; pinned historical versions
still require valid approvals. It probes each unique approved digest directly
and reports a missing digest against its task archive and alias. Source aliases never select
a global catalog mapping or trigger publication during readiness checks.

For an offline build, shared approval validation rejects leading `RUN --network` flags other than `none` before allocating builder resources. Shell arguments and heredoc content do not declare network flags; allowlisted builds keep their existing behavior.

This pins OCI inputs, not packages fetched by `RUN`. Build-time network policy
and provider isolation belong to GE-265A. The code does not publish task images
or use a persistent cloud build cache; the grader rebuilds its own closure.

For older bundles, run the existing runtime metadata backfill to refresh the
discovery index, then publish a new task version containing reviewed approvals.
Backfill cannot turn a mutable alias into an approval, and it never rewrites an
accepted bundle. Plain Harbor/shared-image behavior remains unchanged; explicitly
using `SourceDockerEnvironment` locally enforces the same immutable-image
contract. Terminal Bench 2, then Terminal Bench 4, remains pending dataset
packaging and separately authorized cloud acceptance for both security layers.

New manifests emit source-build protocol 3. Readers retain protocols 1 and 2 for shared
image jobs already in flight, preserving that protocol while attaching agent
outputs. A new runner refuses protocols 1 and 2 when it materializes a source task.
Before deploying this upgrade, drain legacy source jobs: their frozen old runner
images cannot acquire the new approval and network controls through a worker upgrade.
