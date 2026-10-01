---
type: architecture
title: "Skill2Env private task conversion"
description: "External skill intake, isolated NVIDIA conversion, exact-version runtime receipts, and private portfolio history."
status: draft
tags: [skill2env, authoring, harbor, security, portfolio]
sources:
  - resource: "https://github.com/NVlabs/Skill2Env/tree/3fe416cecfeb1ac1d62bd1b5e799f8f248c5ba91"
  - resource: "packages/ge-core/src/ge_core/skill2env/engine.py"
  - resource: "services/api/src/ge_api/services/skill2env.py"
  - resource: "packages/ge-core/src/ge_core/skill2env/runtime.py"
verified:
  by: "codex/skill2env"
  at: "2026-10-01T17:24:03Z"
  method: "Read against the source intake, conversion adapter, runner, worker, migration, portfolio APIs, and web components; focused adapter and portfolio tests. Live GCP acceptance and deployment are pending."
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
  - "packages/ge-core/src/ge_core/skill2env/**"
  - "services/api/src/ge_api/db/tables/skill2env.py"
  - "services/api/src/ge_api/services/skill2env.py"
  - "services/api/src/ge_api/routers/skill2env.py"
  - "services/api/src/ge_api/skill2env_schemas.py"
  - "services/api/src/ge_api/services/owned_run_deletion.py"
  - "services/api/src/ge_api/routers/owned_run_deletion.py"
  - "services/api/migrations/versions/20261001_skill2env.py"
  - "web/src/components/skill2env-*.tsx"
  - "web/src/data/skill2env-client.ts"
  - "infra/gcpbatch/skill2env.tf"
---

# Skill2Env private task conversion

My Tasks includes a Skill2Env section for public GitHub URLs, ZIP uploads, and a
searchable inventory of 2,396 SkillHub entries. Intake reads content without
executing it, pins GitHub to an immutable commit, and stores each selectable
skill separately. ZIP limits are 32 MiB compressed, 128 MiB expanded, and 10,000
entries; links, special files, encrypted entries, duplicate paths, and traversal
are refused. Skill licenses and attribution survive the snapshot.
Downloads and ZIP extraction stream to bounded temporary files; inventory also
counts long text lines in chunks. YAML frontmatter uses the same delimiters as
upstream, with aliases and anchors rejected before upstream parsing. GitHub
rate limits, missing repositories, and network failures return actionable errors.

The converter vendors NVIDIA Research's Skill2Env at the revision above under
Apache-2.0, preserving its planner, prompts, axis sampler, creator retry behavior,
static checker, and Oracle/NOP acceptance. The modified generator accepts trusted
container isolation arguments. The bundle adapter counts lines in bounded chunks
while preserving byte digests. The UI credits NVIDIA Research and links upstream;
SkillHub sources retain their original licenses instead of inheriting NVIDIA's.

A conversion uses the owner's saved native Codex credential and its live model
catalog. The default is `gpt-5.6-sol` with `xhigh` reasoning; an unavailable default
is refused. The planner chooses up to eight workflows, optionally capped by the
owner. At most four creators run concurrently. One active conversion per owner
is admitted under the owner lock, with idempotency for uncertain HTTP responses.

The existing durable worker workflow handles admission, cancellation, restart,
and terminalization. A generation Batch VM runs creator containers without a
Docker socket, using a reviewed egress allowlist and resource limits. Native auth
lives outside the writable workspace; live testing must verify that agent tools
cannot read it. Rotated login state returns only through
Secret Manager and a vault compare-and-swap. Generation must terminate and clear
its secret before a fresh validation VM starts under a distinct service account.
Malformed, short-lived, or foreign-account rotation never replaces saved auth or
blocks terminal cleanup. The native refresh sweep excludes credentials attached
to active conversions. Reconciliation retains foreign deployment jobs and secrets.
Validation receives no model credential. Phase-scoped IAM prevents generation
from writing trusted validation receipts.

The validator freezes public image dependencies and uses GE's isolated source
builder through Harbor. Task agent, verifier, and environment networks are denied.
Oracle must pass and NOP must earn zero. Only the trusted validator writes the
exact Harbor digest, immutable archive, and quality receipt used by the importer.
Successful siblings survive failures; rejected candidates never mint tasks.
Source snapshots, validated request/options documents, and result manifests are
retained contracts. The source manifest has a promoted digest column for CAS GC.

Imported tasks start as owned private drafts. A runtime receipt enables only the
exact owned version on GCP Batch; it never constitutes security approval.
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

Hosted generation is disabled by default. Dedicated pinned outer images, a pinned
Codex child image, distinct service accounts, and explicit egress policies are
required configuration. Unit and database tests are implementation evidence;
they do not certify VM isolation or deployed IAM. Enablement requires actual GCP
proof of metadata/private-network refusal, creator socket isolation, credential
cleanup and rotation, credential-free validation, cancellation, crash recovery,
and an Oracle-pass/NOP-zero task that runs from its private portfolio entry.

A sandbox reduces exposure but does not neutralize prompt injection, native
credential misuse, supply-chain code, denial of service, or forged quality claims.
The isolation controls above address those boundaries. A later publication review
must independently inspect source provenance and license, build inputs and egress,
solution/verifier behavior, embedded secrets, unwanted executable payloads,
resource use, and selected trial disclosure. Passing quality checks never replaces
that review.
