---
type: architecture
title: "Conversion phase isolation"
description: "Conversion phase isolation delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py"
verified:
  by: "claude/code-review-history"
  at: "2026-10-09T20:40:10Z"
  details: "Attestation only (code-review run-folder row, 2026-10-09): one allow-list row for a file outside the app; no claim in this note changes. Earlier: Attestation only (skill overlays, 2026-10-08): test_gcp_batch_runner.py gains one overlay manifest test; nothing this note describes changed."
  method: "Attestation only (code-review run-folder row, 2026-10-09): control_plane_allowlist.toml gains one [[outside]] row for .code-review/src/review_core/launcher/run.py, which names /tmp only to refuse it as the review's run folder; searched the body for code-review, code review, /tmp, temp folder and outside rows: no sentence names this file or row (skill2env-02's one 'code review' hit is an unrelated restack passage). Earlier: Skill overlays (2026-10-08): searched the note body for the agent manifest, task_archive_digests and that test file; no claim rests on the new test. Not re-read otherwise. Earlier: Compaction switch (2026-10-07): searched this note for the mapped files this change touched (credential_channel.py, local_runner.py, client.ts, hooks.ts and the touched test files) and for compaction, channel kwargs and intent-digest wording; it states nothing the change alters; the body was not re-read. Earlier: Scoped acceptance update: read the added evidence passages against the retained repair integrity, source-builder journals, Harbor result and grader diagnostics. The repaired task builds and its four public tests pass in the world container; a real Codex trial completes with six mixed rewards and separate grading, without Oracle/NOP first. The original failed task and trial remain unchanged, both builders and job credential copies are cleaned, and the native login is unchanged. This verifies local execution of a manual task repair, not fresh automatic repair, full-score quality, browser completion or hosted acceptance."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "packages/ge-core/tests/test_gcp_batch_runner.py"
  - "packages/ge-core/tests/control_plane_allowlist.toml"
  - "images/batch-runner/Dockerfile"
  - "infra/gcpbatch/skill2env-runtime.md"
  - "packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py"
  - "packages/ge-core/src/ge_core/config.py"
  - "packages/ge-core/src/ge_core/deployment_switches.py"
  - "packages/ge-core/src/ge_core/gcp_batch/client.py"
  - "packages/ge-core/src/ge_core/gcp_batch/placement.py"
  - "packages/ge-core/src/ge_core/gcp_batch/testing.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/gcp_runner.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/runtime.py"
  - "packages/ge-core/tests/plugins/skill2env/test_generator_security.py"
  - "packages/ge-core/tests/plugins/skill2env/test_runtime.py"
  - "packages/ge-core/tests/plugins/skill2env/test_phase_runtime_feedback.py"
  - "packages/ge-core/tests/plugins/skill2env/test_gcp_runtime_feedback.py"
  - "packages/ge-core/tests/plugins/skill2env/test_phase_second_wave.py"
  - "packages/ge-core/tests/test_build_batch_runner_image_script.py"
  - "scripts/build_batch_runner_image.py"
---

The common runtime bounds candidate handoff and packages new creations without running Harbor. Explicit revalidation runs Harbor without the creator login; native credential protections remain enforced. The optional Batch adapter retains separate phase receipts and cleanup. Hosted acceptance is deferred; no Terraform resources ship with this feature.

The real Docker fake-login test runs bash with the generator launch policy and checks direct, symlink and procfs reads. The common phase executor materialises admitted source and task archives beneath owned execution state; the host-boundary registry records that disk use.

The optional Batch phase removes its usable login before publishing rotated bytes. Nested cleanup closes the network and both storage clients even when another cleanup step fails; malformed request identity also closes those clients. Local fake-port tests cover creator and rotation failures, credential refusal, cleanup failure, and credential-free validation receipts without contacting GCP.

The secured Harbor adapter refuses missing or multiple trial results, trial exceptions, and absent verifier rewards. Hermetic coverage checks those refusals and the single-trial execution bounds.

Archive transfer uses a bounded object prefix and a separate compressed ceiling for tar and gzip overhead. Creator hosts pass the canonical network-policy parser before proxy startup; the phase host logs Docker into the trusted registry before private pulls.

The Batch adapter normalises network paths, resolves sidecar digests and cancels inactive live jobs before applying terminal retention. Retention starts at the final provider event time, with creation time used only when events are absent. Validation waits for durable owner-login reconciliation and deletion. Every launch requires a trusted admission callback; an unbound runner refuses configured hosted execution before code, secret or job writes.

Initial credential creation is preceded by a durable secret intent. Retrying interrupted creation reuses the exact provider payload, and recovery cannot launch generation without a saved version. A separate completion object preserves login deletion across stale journal writes from different workers.

Artifact Registry sidecars require the matching Docker login host during readiness. Initial and rotated hosted credentials are bounded at 64 KiB; rotation refusal still removes the local login and closes network and storage channels. Local credential limits remain unchanged.

Skill2Env requests version-add rights only for its generation identity on the job-owned secret. Existing secret clients retain accessor-only defaults. Reconciliation reports malformed managed secret IDs as foreign resources and preserves them for operator review.

Mock regressions cover these boundaries without cloud resources or credentials. The worker now binds shared job admission and image preparation. Hosted acceptance still requires a real conversion through the app; local phase tests do not establish it.

Both phase launches ship worker wheels through `GcpBatchClients.tree_cas` and set `CODE_STORE_ENV` to `gs://{settings.storage.bucket}`, matching the ordinary Batch runner. Task trees use the same shared CAS bucket. Control records remain in the Batch bucket under `skill2env/control/<job>/`. The two-phase regression uses distinct CAS stores and checks actual wheel bytes in the shared store and their absence from the Batch store.

Archive export and extraction allow the validator’s aggregate handoff: eight task trees bounded independently at 10,000 entries and 128 MiB, their containing directories, and a 64 KiB inventory. The compressed ceiling derives from that aggregate byte and entry budget. Per-task validation still applies after extraction.

Hosted creator and build hosts pass the canonical network-policy parser during readiness, before secret or Batch writes. Secret accessor and optional generation-version-add bindings commit in one policy update using the fetched etag; complete policies remain untouched. Offline protobuf regressions enforce this behavior.

Secured Oracle/NOP acceptance rejects terminal or malformed root and step reward-error sidecars. Readiness and runtime share the creator memory calculation: reserve 2 GiB for the host and Docker plus two 256 MiB network helpers, then require at least 6 MiB per creator. Impossible limits refuse before credential or capacity writes. Hosted readiness also bounds declared CPU/RAM by the selected custom VM shape and requires the fixed validator workload plus host/network reserve to fit; locally unverifiable predefined and shared-core shapes are refused.

Cancellation has a separate durable marker that stale handle writes cannot erase. Recovery honors bound completion receipts when provider retention removes a phase job. Deadlines prevent a fresh validation launch; failed or cancelled launched generation waits for owner-login reconciliation before terminal cleanup. Runtime and rotation probes retain the handle's original provider location, and malformed managed job labels appear in foreign-job reports. Fixtures complete the owner-login barrier before asserting terminal cleanup and keep their original refusal and retention assertions.

Readiness requires the configured registry login for private Codex child images. Trusted operator images may use another Codex release; the upstream version pin covers the default generated image. Revalidation follows the inventory path independently of the generated task name. Login release journals reconciliation before deletion, so a lost deletion acknowledgement can retry without rereading the deleted secret.

The owner retained existing run isolation and shared phase identities for the current single-owner exploratory deployment. Only the trusted host receives that identity; generated workloads have enforced network isolation without cloud credentials or a Docker socket. Future multi-user runs still require owner-scoped authority through GE's run integration. This decision adds no IAM integration or provisioning. The worker binds hosted admission to the existing claimed job and shared VM ceiling. A compromised-host scenario is distinct from a demonstrated sandbox access path.

The fake-login Docker control uses an owned offline network container, matching the enforced creator namespace; setup and cleanup commands pass through the inference probe unchanged. Direct, symlink and procfs credential reads are denied, workspace writes remain usable, and both owned containers are removed. This control invokes no model or cloud API.

Hosted creator defaults copy the shared generation-host tuple. Build defaults derive Docker Hub transport hosts from the shared registry policy, including Cloudflare and R2 delivery, and retain the existing package-manager hosts. Explicit host overrides and independent mutable settings lists remain supported.

Launch rechecks durable cancellation after readiness, wheel staging and admission, then cancels a VM created across the remaining race. Stale handle saves retain the recorded terminal cancellation. Orphan reconciliation probes each known inactive handle's exact phase names across provider-region changes and refuses foreign ownership labels.

Recovery refuses a configured launch namespace that differs from the persisted intent, before readiness or writes, and rechecks after admission. The unchanged journal permits recovery when matching settings are restored; existing jobs remain pollable at their saved names. Completion reads take at most 4097 bytes and reject receipts exceeding 4096 bytes before JSON parsing.

The production image resolver refuses non-Artifact Registry hosts before HTTP or token access. Its regression verifies refusal before phase writes; the public-sidecar port test uses an injected capable resolver and does not establish production public-registry support.

Validation result transport is bounded at 64 KiB before schema parsing. A complete eight-candidate result at the boundary remains accepted; one extra byte is refused. Both checks fail before the bound and pass unchanged afterward.

Rotation reads and release share a generation-stop check. An absent provider job requires a bound generation receipt or durable stop evidence; a pending create retains its login. Stopped pre-launch no-version intents delete the exact job secret, and status retries interrupted deletion without an external rotation callback. A missing version after a provider VM or bound completion receipt still waits for owner reconciliation. Credential creation checks durable stop state before and after its provider call; a late secret cannot resurrect released login state. Launch rereads the durable credential barrier after admission and refuses a generation whose login was reconciled meanwhile.

Both phase account settings reuse the runner-builder service-account email pattern at construction. Direct and environment-loaded typos cannot construct runner settings. Harness account values now match the actual provider email shape; this validates syntax, not IAM authority.

Polls waiting on a running VM or owner-login reconciliation return progress without rewriting the phase journal. Delayed provider replies therefore cannot erase a later phase transition or terminal validation result. Controlled overlapping-poll regressions cover both paths; ordinary workflow polling remains sequential, while Temporal heartbeat retries can overlap before an old worker receives cancellation.

Owner intake, generation, revalidation and tool configuration share the runner's static readiness settings through `Settings.skill2env_missing()`. Hosted settings require both the private Batch network and subnetwork and matching Artifact Registry sidecar and Codex image hosts before source I/O or quota admission. Docker intake keeps the local runner's exact lowercase environment boundary. Dynamic image inspection and the trusted phase-admission callback remain runner checks.

Generation and validation default to the ordinary configured Batch runner image. Optional phase overrides retain converter-specific publication authority; the default uses the ordinary GCP Batch publication. The worker keeps a separate image policy for each phase and checks the selected immutable image before Batch creation. A trusted Batch entrypoint override selects the registered conversion module through the common bootstrap. Disabled conversions publish no phase policies. Wheel staging uses shared task CAS; task Dockerfiles build on the execution VM.

The configured normal runner account supplies both phases unless an existing phase
account is explicitly selected. Enabling Skill2Env on a configured stack needs no
separate phase identities or published Codex image. The execution host builds the
bundled authoring Dockerfile and lockfiles through `TaskImageBuilder`, retaining
the image until authoring finishes and cleaning only its owned build resources.
The default build allowlist includes `snapshot.debian.org` for that pinned recipe.
Task agent/world and grader recipes remain separate task-owned definitions.

Fresh local default authoring completed with no creator-image override or cloud
job. The generated task's separate recipes and structural evidence were retained;
a requested ordinary trial exposed an incorrect authored test-count assertion
before solver execution. No runtime-validation success or reward is claimed.

A separate manual task repair preserves the original failed version and its build
guard. Its normal local Harbor trial built both agent/world and grader recipes,
executed Codex and produced six mixed rewards without a trial exception. Both build
journals record completed cleanup. This proves local execution of that repaired
task, not automatic repair, an all-pass task, or hosted isolation acceptance.

## Supplied project input (2026-10-07)

The shared generation engine acquires optional pinned project inputs through the existing generation egress namespace and trusted creator image, without mounting a model login for acquisition. Its candidate handoff includes the original regular-file snapshot and bounded provenance. Validation writes that snapshot to the shared task CAS and verifies the candidate initial project before retention. Batch control markers keep their existing location.
