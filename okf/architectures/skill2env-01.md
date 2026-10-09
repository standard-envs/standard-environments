---
type: architecture
title: "NVIDIA Skill2Env package"
description: "NVIDIA Skill2Env package delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "packages/ge-core/src/ge_core/plugins/__init__.py"
  - resource: "packages/ge-core/src/ge_core/plugins/skill2env/contracts.py"
  - resource: "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/UPSTREAM.md"
verified:
  by: "claude/code-review-history"
  at: "2026-10-09T20:40:10Z"
  method: "Attestation only (code-review run-folder row, 2026-10-09): control_plane_allowlist.toml gains one [[outside]] row for .code-review/src/review_core/launcher/run.py, which names /tmp only to refuse it as the review's run folder; searched the body for code-review, code review, /tmp, temp folder and outside rows: no sentence names this file or row (skill2env-02's one 'code review' hit is an unrelated restack passage). Earlier: Scoped private-creation correction: read only the changed creation, receipt and execution passages against engine.py, both phase runtimes, TaskPostChecker, the importer and sandbox admission. The affected Skill2Env core/API/worker suite passes 1,445 checks with two deselected; seven-source-file mypy and Ruff pass. A local existing-task packaging check preserves the python-dotenv task recipes and its 42-file project archive, without trial rewards. Fresh authoring and hosted creation remain pending. Earlier evidence: Attestation only (allow-list row name, 2026-10-06): control_plane_allowlist.toml's row for skill2env/local_runtime.py names _run_phase, the function that calls materialise_bundle, where it named run_phase; searched the body for run_phase, allow-list, control-plane and materialis: hits only on the network allowlist, Compose overrides, the builder and the storage registry's audit and publication rows; no sentence names the row's function. Earlier: No host state (2026-10-05): attestation only; the allow-list's OPEN class is renamed SCRATCH and the guard refuses OPEN. The body's one control-plane sentence names the audit and publication rows (EH and DT), which keep their class and reason. Earlier: EC2 lane retired (2026-10-05): attestation only; searched the body for allow-list, control-plane, lane and ec2: the one control-plane sentence names the skill2env audit and publication rows, which this change does not touch. Earlier: PR 681: read the shared creator-memory helper and fixed validation CPU/RAM constants against settings and runtime. The default validation overrides remain 2 CPUs and 4096 MiB. The combined 1464 affected checks pass with one Docker case excluded; the real local fake-login filesystem and private-network controls pass separately. These controls invoke no model or cloud API."
  details: "Attestation only (code-review run-folder row, 2026-10-09): one allow-list row for a file outside the app; no claim in this note changes. Earlier: Attestation only (allow-list row name, 2026-10-06): one function name in one allow-list row; no claim in this note moves. Earlier: No host state (2026-10-05): attestation only; no skill2env audit or publication row moves. Earlier: EC2 lane retired (2026-10-05): attestation only; control_plane_allowlist.toml loses its build_ec2_runner row and no skill2env row moves."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "packages/ge-core/tests/plugins/skill2env/test_contracts.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_boundaries.py"
  - "packages/ge-core/tests/plugins/skill2env/test_generator_image_integrity.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_audit.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_lifecycle.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_second_wave.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_third_wave.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_fourth_wave.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_fifth_wave.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_sixth_wave.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_seventh_wave.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_eighth_wave.py"
  - "packages/ge-core/tests/plugins/skill2env/test_creator_network_bootstrap.py"
  - "packages/ge-core/tests/plugins/skill2env/test_creator_lifecycle_resources.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_receipt_write_feedback.py"
  - "packages/ge-core/tests/plugins/skill2env/test_public_cli_setup.py"
  - "packages/ge-core/tests/plugins/skill2env/test_inherited_base_policy.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/__main__.py"
  - "packages/ge-core/tests/plugins/skill2env/test_contract_digest_feedback.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_separate_grader.py"
  - "packages/ge-core/tests/test_image_sources.py"
  - "packages/ge-core/src/ge_core/harbor/image_sources.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_source_boundary.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/generator-package.json"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/generator-package-lock.json"
  - "packages/ge-core/tests/control_plane_allowlist.toml"
  - "packages/ge-core/tests/plugins/skill2env/test_review_shape_20261005.py"
  - "packages/ge-core/tests/plugins/skill2env/test_review_bundle_shape_20261005.py"
  - "packages/ge-core/tests/plugins/skill2env/test_review_consumer_policy_20261005.py"
  - "packages/ge-core/tests/plugins/skill2env/test_review_network_policy_20261005.py"
  - "packages/ge-core/tests/plugins/skill2env/test_generator_policy.py"
  - "packages/ge-core/src/ge_core/plugins/__init__.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/__init__.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/LICENSE"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/THIRD_PARTY_NOTICES.md"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/UPSTREAM.md"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/__init__.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/__main__.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/axes.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/batch.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/buildaudit.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/bundle.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/cli.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/generator.Dockerfile"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/generator.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/models.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/output.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/pipeline.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/prompts.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/submit.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/task_config.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/tracker.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/validation.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/contracts.py"
  - "pyproject.toml"
---

Vendored Skill2Env preserves NVIDIA Research attribution, Apache-2.0 licensing and retained third-party notices. The package contains the upstream generator Dockerfile and bounded GE request contracts; it includes no skill corpus or collection license archive.

The pinned NVIDIA snapshot retains its Apache-2.0 license and upstream revision in `_upstream/UPSTREAM.md`; it includes no SkillHub corpus. GE changes bound bundle line reads, pin registry digests, align creator prompts with Harbor contracts, and enforce native-login isolation in the generator. The GE-modified vendored converter participates in GE lint, formatting and type checks; only prompt text has a documented E501 exception. Shared CLI state lives beside the job-owned credential and has no blanket shell approval rules.

The image auditor pins continued FROM instructions with the parser used to inventory bases; heredoc bodies remain unchanged. Successful registry responses with different manifest bytes are refused immediately. Creator retries use native CLI error events and stderr, excluding agent messages. Boundary tests cover regular-tree limits, partial revalidation authority and model-default parity.

The contracts define the passing validation summary once; the trusted writer and importer use that same immutable mapping.

The contracts also hold the creator memory reserve, per-worker minimum and fixed Harbor validation CPU/RAM limits. Hosted readiness and the phase runtime use the same calculation, so a budget the creator cannot run is refused before credentials or capacity are allocated.

Retained resume markers now require task structure and accepted digests. Staging rechecks admitted source bytes, source reads reject special files, and authoritative task writes refuse linked or special trees. CLI exits release private state, and cancellation prevents publication even during the task copy.

Audit acceptance rejects Harbor terminal reward sidecars, nonfinite or out-of-range dimensions, and any NOP dimension above its configured ceiling. Base pinning hashes a complete manifest or index so Docker retains the requested platform. The default creator image uses an official immutable Node index, a fixed timestamp Debian snapshot and an npm integrity lock; prepared execution uses its inspected local image ID. Operator-provided images remain a trust input, with hosted signing deferred. The local arm64 build and fake-login sandbox probe passed without cloud resources.

Standalone batch summaries count terminal intake failures, and resumed partial receipts retain their failure gate without rerunning accepted tasks. Corpus manifest merges require unchanged accepted digests and relative paths within the output root. The CLI refuses overlapping source, output and private state paths; run tracking requires a new or empty directory.

Failed creator setup removes its allocated workspace. Native stdout, stderr and surfaced failures use the shared credential scrubber with safely registered supplied login values. Native error events determine retry eligibility before redaction; agent messages do not grant retries. Tests use opaque fake login values.

Task checks refuse absolute asset symlinks before relocation. Org rewrites use non-following, nonblocking descriptors and require a regular file with one link. The standalone auditor refuses external Dockerfile frontends and remote ADD before registry or Harbor calls, preserving local ADD and heredoc content. Oracle acceptance requires each reward dimension to equal one.

The earlier fake-login probe demonstrates its tested filesystem denial. Docker outer-profile exceptions allow the nested Codex sandbox to start; neither that probe nor this follow-up proves resistance to every sandbox bypass. Current standalone conversion and solver evidence is recorded below; it does not establish the later GE runtime adapter or hosted launch path.

Resume requires the existing marker to bind accepted task bytes to the pipeline's admitted source digest. Fresh source inventory binds bytes, canonical executable modes and file-link targets; directory links are refused. Edited, added or removed files and older unbound markers invalidate resume; structural task discovery cannot substitute for acceptance. The marker retains complete accepted attempt metadata so a crash before the final manifest can resume without losing task names, axes or counts.

Public-task privacy scans include invalid UTF-8 and binary assets, preserve case-insensitive provenance matching and keep overlap for the complete token length. Unreadable assets fail the privacy check. Source metadata uses bounded descriptor reads with a 64 KiB byte cap; complete large skill bodies and assets remain supported. Axis classification reads only its 20,000-character prefix.

Publication cleans partial staging on copy, rename or interruption failures. The consumer's creator-workspace cleanup starts before private state persistence. Standalone generation refuses credential paths and file aliases inside source, public output or private run trees before tracker writes. All 250 enumerated upstream functions, methods and classes have concise docstrings; NVIDIA copyright, SPDX headers and retained notices remain intact.

The standalone audit refuses variable-expanded or literal remote ADD source operands before registry resolution. Local ADD destinations and flags may contain variables; shell and JSON forms preserve heredoc file bodies. A changed-source control runs the real batch, pipeline and publication code with a fake creator: the new accepted task receives a fresh name, the receipt binds the new source, and the earlier immutable version remains in the corpus. It passes on the pre-fix implementation. The VM runbook now names main's required `b95e8a0c7d21` schema head and its actual predecessor chain; this documentation update performs no migration or deployment.

Dependency notices identify the exact Node 22.19.0 multiarch index, fixed `20260920T000000Z` Debian repository snapshots and npm integrity lock for Codex 0.146.0. A different CLI version requires a trusted operator-supplied image. SkillHub links point to NVIDIA’s separately maintained upstream inventory; no corpus or collection license archive is bundled.

Task privacy checks accept project tests inside the environment build context, including tests in a COPY destination. Parent-path references, actual credential files and private source provenance remain refused. Registry resolution uses one lock per exact image reference, preserving tag case; its shared cache lock is held only for short map operations. Unrelated and already-cached bases progress while another key is resolving, same-key callers share one lookup, and a failed lookup remains retryable.

The auditor uses GE’s existing Docker dependency parser for the default final-stage closure. External COPY and RUN mount references outside audited FROM images are refused before registry or trial calls; stage aliases and indices remain supported. Quoted RUN flag values are normalized without parsing shell commands. This check does not attest an unspecified alternate build target. Unsupported pins and returned manifest bytes that differ from a valid pin are candidate policy refusals; genuine registry failures retain their infrastructure status.

Credential-directory checks use casefolded task-relative paths, so a workspace under .codex does not make ordinary task assets credentials. Privacy checks hash nonempty private tests outside tests/public/ and all solution files in 64 KiB chunks and refuse byte-identical environment assets even after renaming. Only equality between the exact tests/Dockerfile and environment/Dockerfile recipe paths is exempt; unrelated project tests remain allowed. This static check detects exact copies, not transformed or semantic disclosure. A deeper security review remains deferred.

Generated tasks use Harbor’s existing separate-grader protocol. The host authors an independent offline verifier environment and requires tests/Dockerfile; static revalidation refuses shared mode. Harbor builds the grader from tests/, keeps it out of the solving container, and transfers declared artifacts to their original paths. Host validation restricts transferred paths to /workspace so they cannot replace private grader code or image executables. Creator prompts specify both role recipes and the artifact contract. The auditor applies the public-image policy to each role, pins both Dockerfiles before trials and resolves shared references once. These local fake-boundary checks do not replace a real conversion and solver trial.

A hand-authored local Harbor control passed Oracle 1 and NOP 0 with no trial exceptions and separate verifier mode. The Oracle agent and grader had distinct hostnames; world-only data was absent from the grader, its private rubric was present, and the Oracle asserted that private tests were absent from the agent. Owned containers were removed. The private proof is in separate-grader-control-20261004/proof.json; this control verifies the protocol, not a fresh creator/model conversion.

Standalone creator calls now own GE’s allowlisted public-address network unless a higher GE caller supplies its enforced container namespace. The default host tuple lives in plugin contracts and an operator can replace it with exact hosts through the CLI. Version and sandbox probes run without network access. Network setup failure and normal closure remove the owned namespace; existing callers reuse their sidecars. The nested native-login filesystem policy remains in force.

Standalone startup builds a missing egress helper from the installed, pinned Harbor package's trusted context under its content-addressed linux/amd64 name before allocating a network. Existing staged images are reused, and callers supplying an enforced namespace skip helper setup. This trusted bootstrap can download its image dependencies; generated task builds remain offline. Build failure stops before namespace allocation. Real Docker validation used an absent private proof tag, started and reused the network, and removed its owned containers and image; no model ran for that check.

Source staging materializes only admitted files, verifies source and staged bytes and canonical 0644/0755 modes, and retains admitted internal file links. Directory links are refused. Task digests include canonical executable modes, completion markers use schema 1.3, and publication checks the copied digest before recording acceptance. Manifest replacement opens parent directories without following links and atomically replaces the destination inode, preserving outside symlink and hardlink canaries. Names used for path components retain short-name behavior and cap long names with a stable digest suffix.

Anonymous registry resolution runs with a temporary empty Docker config, clears inherited authentication/context settings, and retains trusted Buildx discovery without copying credential configuration. Operator configuration stays unchanged. Candidate limits cannot exceed the shared 128 MiB admission cap. Workflow and creator-result JSON reads require nonfollowing, nonblocking, regular single-link descriptors and a 64 KiB bound. Metadata parsing refuses YAML aliases and bounds node count and depth before normalizing structured licenses; name and description must be text. CAS references use the shared digest contract, while source bundle fingerprints retain their bounded existing wire representation.

Pinned-project admission reserves half the candidate budget for authored task files: the acquired checkout and Git metadata must fit 64 MiB and 5,000 entries before planning. Completed tasks, including mutable Git bookkeeping, retain the shared 128 MiB/10,000-entry cap; original source bytes, modes and objects must still match the admitted snapshot.

Task-level Compose overrides are refused for both roles before registry or trial calls; nested project Compose fixtures remain supported. Dockerfile span rewriting follows the shared parser’s directives, escape characters, continuations and heredoc handling. The host trial supplies an offline build overlay for both role images, and generated GE metadata declares build_network none. Explicit RUN network overrides and security entitlements cannot relax that boundary. Dependency acquisition occurs during allowlisted generation; role builds install vendored pinned dependencies offline. Registry resolution and base pulls remain separate online operations.

The fixed tests/public/ subtree permits duplicated public project tests and dependency assets. A fingerprint that also appears in private tests outside that subtree or anywhere in solution/ remains refused, including binary and renamed copies; the exact recipe-pair exemption is unchanged. No creator-authored whitelist authorizes a private copy. These controls detect exact bytes and do not attest transformed or semantic secrecy; public release still requires the deferred security review. Original-module comparisons use the same final assertions with fake registry and trial boundaries; they do not establish a fresh model conversion.

The hand-authored offline-build Harbor control passed answer 1 and separate 1 with no exceptions. Both image recipes assert that public TCP is unavailable during RUN, and their role checks verify the build marker. Agent and grader containers are distinct. The same two role recipes fail without the overlay with the expected unexpected-build-egress assertion. Evidence lives in offline-build-control-20261004/proof.json and negative-proof.json; these hand-authored controls do not establish fresh creator/model acceptance.

The fake-login sandbox probe preserves job cleanup labels and resource limits while replacing supplied network flags with none. Three argument-shape cases failed before this correction and pass afterward; the preexisting local job-label assertion remains unchanged.

Creator instructions keep unchanged scaffolding for reference variants under tests/public/ and privately store only changed reference files or a repair patch. Grading assembles the reference from those inputs; a second unchanged copy under a private path remains refused.

A fresh standalone CLI conversion on 2026-10-04 used native Codex 0.146.0 and gpt-5.6-sol with high reasoning to generate a CSV invoice repair task. One creator invocation produced one automatically retained task. Oracle scored 1 on all five dimensions and NOP scored 0; a real Codex Harbor solver then scored 1 on all five with no trial exception. The accepted task digest stayed 569d90693be31b0afdb789e378bc6704ba841d43ab08d7051b60ad8279f810c7. Private evidence is under ~/.cache/ce-review-skill2env/standalone-678-functional/; no cloud resources were created.

The solver run supplied explicit public installer hosts through Harbor's run configuration without editing the task. Earlier installer attempts failed before model execution and remain recorded. The combined GE runtime adapter at 8e8b824f534bdb5ada3cb18359fed4a90b611616 failed its pinned base lookup under its offline builder policy; that failure is preserved for the app path's validation. This local development evidence creates no Mac dependency for production.

Standalone creator processes receive missing default limits of 2 CPUs, 4096 MiB memory and 256 PIDs while preserving trusted caller resource options. Private CLI-state cleanup runs even when network teardown fails, propagates failures and retains failed network ownership for cleanup retry. Runner settings are validated before durable tracking is created, and the public package exposes the existing CLI through python -m ge_core.plugins.skill2env.

Completion markers use the same descriptor-bound atomic replacement as corpus manifests, preserving outside linked-file canaries. Submission with --org rewrites and publishes private copies, leaving accepted task bytes, digests and receipts unchanged; staging is removed after success or failure. These local boundary tests do not publish a corpus remotely.

Public base resolution now inspects configs through the resolved immutable manifest/index reference before caching it. Any inherited ONBUILD instruction in any returned platform config is refused before Harbor; unavailable or malformed config evidence remains an infrastructure refusal. This prevents inherited mutable ADD/COPY sources from bypassing the authored Dockerfile policy. The prompt's phase overview now states the same offline RUN rule as its dependency instructions.

The blanket Ruff exclusion and mypy ignore_errors override were removed after an independent Claude Opus 5.5 concurrence with the repository-rule read. Import modernization, literal wrapping and type corrections preserve runtime interfaces and attribution; a shared typed summary describes existing pipeline/batch JSON fields. Actual Ruff and mypy checks pass across the complete converter.

Creator and fake-login probe containers set no-new-privileges and drop all Linux capabilities. A real Docker probe still enforced native-login read denial with these restrictions; actual creator argv regressions failed before the flags and passed afterward.

The local GE builder now separates approved immutable registry fetches from offline RUN instructions. Two real Docker cases confirm both role recipes build with no external routes and fail the same network assertion when only the offline option is removed. The original builder fails pinned-base resolution; two unit regressions fail on it while the allowlist control passes. All 576 converter/source/network/builder checks pass with 16 Docker cases excluded. This local build proof does not establish a fresh app conversion or solver trial on the changed stack.

The combined app conversion at 90991f2bc65d1e32ab4b721df28ca51f3e5ca544 built both role images, then failed Oracle startup because the generated grader set ENTRYPOINT to /tests/test.sh and exited before Harbor could execute grading. The task was rejected and its generated files remain unchanged. Creator instructions now explain Harbor's keepalive-then-exec lifecycle, and static validation refuses nonempty grader ENTRYPOINT instructions while permitting an empty reset. Three final regression cases failed before this fix with three controls passing; all six now pass within 582 affected checks, with 16 Docker cases excluded. This check does not establish a new accepted conversion or solver result.

Fresh review fixes preserve the final consumed line index when pinning continued FROM instructions, read prior corpus manifests through the existing nonblocking single-link JSON reader with an 8 MiB ceiling, normalize accepted private run roots to mode 0700, and fence queued creator launches after cancellation. Process creation and registration share the cancellation lock. Nine final regression cases fail on the original code with six existing controls passing; all 591 affected checks pass with 16 Docker cases excluded. The native-redaction fixture now supplies the real tracker's cancellation field without changing its assertions. Local image builds have no per-job disk quota; CPU, memory, network isolation and source-size limits do not bound expanded build layers or cache. GE now refuses CLI generation through both module entry points before run creation or Docker execution. The private pipeline remains an internal runtime dependency for conversion on disposable VMs; no new VM infrastructure is introduced here.

The subsequent combined app candidate passed grader startup without a Harbor exception but was rejected because Oracle's repository-preservation dimension was zero. All 46 tracked files and executable bits matched the public reference; HEAD, review ref and semantic staged entries also matched. Only mutable .git/index cache bytes differed. Creator guidance now defines preservation through tracked content, modes and required semantic Git identities. The rejected generated verifier and score remain unchanged; a fresh candidate is required to validate that guidance.

Both real module CLI subprocesses previously reached Docker and created private run state with the final regression assertions unchanged. After the dispatch refusal, both exit with the disposable-VM requirement without Docker calls, output or run creation; the credential canary remains unchanged. The four existing CLI validation/help cases still pass. All 593 converter, image-source, task-builder and source-network checks pass with 16 Docker cases excluded. This verifies the local entry-point refusal, not a fresh hosted conversion or solver trial.

The control-plane storage registry now names the existing audit temporary overlays/anonymous registry config as execution-host work and the explicit Harbor publication CLI copies as desktop-tool work. Its unchanged guard failed on the two missing imports before this update and all eight checks pass afterward. The broader pre-push run reported 12,037 passing checks, seven skips and four failures: this registry omission, a capacity check that passes alone on a fresh owned database, and two TLS checks whose SHA-256 correction is already on current main.

The 2026-10-05 review batch binds admitted directory paths into source identity and stages empty directories through non-following directory descriptors. Candidate validation refuses hardlinked regular files before host configuration and audit; digest rewriting replaces only the matched FROM image span, preserving platform flags. Generated task metadata explicitly selects GE on_demand builds. After pinning, the auditor records exact inspected source-image approvals before the accepted task digest, including audited external COPY aliases and scratch-only empty tables. A copied retained task reaches the ordinary GE inspector and approval validator for both roles. The CLI refusal remains intentional because shared Docker storage has no per-job disk bound.

All 445 package checks pass, including unchanged regressions that failed before these fixes. The offline flag checks enforce an explicit shared contract; BuildKit default inherits the build-level network mode, so no default-network bypass is claimed. Hosted conversion and real solver acceptance on the changed stack remain pending.

Two real Docker role-build cases passed on this review batch: both role recipes fetch their pinned base and verify offline RUN, and removing only the offline option makes the same recipes fail their network assertion. Scoped Ruff and mypy pass. This is local Docker build evidence; no new cloud resource, app conversion or solver result is claimed.

The final combined scoped run passed 679 checks with 19 Docker cases deselected. An additional broad Docker run passed 131 cases and failed the existing three-second interrupted-build timeout case during helper setup. That unchanged case failed alone on fresh temporary state both with the current files and with the published 733cc4290ab008e94ab0bb9f6d9434fc471580fe network/approval modules loaded in a separate process; neither run reached recipe execution. Its timeout assertion was not changed.

The next review round exposed an incorrect explicit-Docker-Hub-port assumption in the first transport regression. BuildKit maps only the unqualified docker.io authority to registry-1.docker.io; GE now refuses port-qualified docker.io references before allocation. Other registries retain the supported 80/443 authority behavior. The stronger admission tests fail on the previous head and pass without changing their final assertions after this refusal. The reported continued-FROM failure is refuted by the existing exact-output regressions: pinning already rewrites the joined logical instruction before clearing its physical continuation lines. A two-line code note records that distinction.

The follow-up passes 680 scoped checks with 19 Docker cases excluded, both real offline role-build/control cases, scoped Ruff/mypy and strict OKF checks. The two explicit-port admission assertions fail on the previous head and pass unchanged after the refusal.

SkillSource now has an optional original_source_url field for author attribution. SkillHub intake keeps this separate from the mirror URL and commit that identify downloaded bytes; existing requests without the field remain valid. The intake regression verifies both provenance values on a stored source preview.

The image auditor preserves an existing, validated source-image approval table when recording base pins and refuses approvals with a different content digest. Equal-digest mirror selection therefore remains the same during Oracle/NOP and in the retained task; an unavailable selected mirror fails the audit.

The shared auditor resolver permits at most 16 distinct image dependencies per candidate lookup, refusing excess references before any registry command. This bound applies to preparation and exact-version auditing; repeated references still reuse the digest cache. Multi-stage fixtures include internal COPY references so every declared stage is part of the inspected build.

Private task creation now defers the byte-identical grader-copy check to requested runtime validation, allowing the same starting project in both image contexts. Both creation checks and requested validation still scan for credentials and private source provenance. The upstream checker defaults remain strict for standalone validation callers; GE opts out only while authoring or packaging a private creation.

## Supplied project input (2026-10-07)

Supplied-project authoring keeps exact Git objects and source under `environment/project`. The creator prompt requires the world Dockerfile to copy that project and restore Git links inside the container; private answers remain in the separate grader. Both prompts use the same assignment, and failed acquisition cannot fall back to a fixture.
