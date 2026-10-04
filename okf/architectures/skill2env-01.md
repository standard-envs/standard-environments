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
  by: "codex/skill2env"
  at: "2026-10-04T19:48:11Z"
  method: "Reviewed ADD source operands, default-target image dependencies, pin policy, relative credential paths, private grading copies and both image roles. New targeted regressions and original-module controls verify these boundaries with fake registry and trial calls. A hand-authored local Harbor control verifies separate containers; fresh model conversion remains pending."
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
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_separate_grader.py"
  - "packages/ge-core/tests/test_image_sources.py"
  - "packages/ge-core/src/ge_core/harbor/image_sources.py"
  - "packages/ge-core/tests/plugins/skill2env/test_upstream_source_boundary.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/generator-package.json"
  - "packages/ge-core/src/ge_core/plugins/skill2env/_upstream/generator-package-lock.json"
  - "packages/ge-core/tests/control_plane_allowlist.toml"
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

The pinned NVIDIA snapshot retains its Apache-2.0 license and upstream revision in `_upstream/UPSTREAM.md`; it includes no SkillHub corpus. GE changes bound bundle line reads, pin registry digests, align creator prompts with Harbor contracts, and enforce native-login isolation in the generator. Vendored source stays outside GE lint and type scopes. Shared CLI state lives beside the job-owned credential and has no blanket shell approval rules.

The image auditor pins continued FROM instructions with the parser used to inventory bases; heredoc bodies remain unchanged. Successful registry responses with different manifest bytes are refused immediately. Creator retries use native CLI error events and stderr, excluding agent messages. Boundary tests cover regular-tree limits, partial revalidation authority and model-default parity.

The contracts define the passing validation summary once; the trusted writer and importer use that same immutable mapping.

Retained resume markers now require task structure and accepted digests. Staging rechecks admitted source bytes, source reads reject special files, and authoritative task writes refuse linked or special trees. CLI exits release private state, and cancellation prevents publication even during the task copy.

Audit acceptance rejects Harbor terminal reward sidecars, nonfinite or out-of-range dimensions, and any NOP dimension above its configured ceiling. Base pinning hashes a complete manifest or index so Docker retains the requested platform. The default creator image uses an official immutable Node index, a fixed timestamp Debian snapshot and an npm integrity lock; prepared execution uses its inspected local image ID. Operator-provided images remain a trust input, with hosted signing deferred. The local arm64 build and fake-login sandbox probe passed without cloud resources.

Standalone batch summaries count terminal intake failures, and resumed partial receipts retain their failure gate without rerunning accepted tasks. Corpus manifest merges require unchanged accepted digests and relative paths within the output root. The CLI refuses overlapping source, output and private state paths; run tracking requires a new or empty directory.

Failed creator setup removes its allocated workspace. Native stdout, stderr and surfaced failures use the shared credential scrubber with safely registered supplied login values. Native error events determine retry eligibility before redaction; agent messages do not grant retries. Tests use opaque fake login values.

Task checks refuse absolute asset symlinks before relocation. Org rewrites use non-following, nonblocking descriptors and require a regular file with one link. The standalone auditor refuses external Dockerfile frontends and remote ADD before registry or Harbor calls, preserving local ADD and heredoc content. Oracle acceptance requires each reward dimension to equal one.

The earlier fake-login probe demonstrates its tested filesystem denial. Docker outer-profile exceptions allow the nested Codex sandbox to start; neither that probe nor this follow-up proves resistance to every sandbox bypass. Fresh end-to-end conversion and real solver validation remain required before publishing the changed source.

Resume requires the existing marker to bind accepted task bytes to the pipeline's admitted source digest. Fresh source inventory rejects edited, added or removed files and unbound old markers; structural task discovery cannot substitute for acceptance. The marker retains complete accepted attempt metadata so a crash before the final manifest can resume without losing task names, axes or counts.

Public-task privacy scans include invalid UTF-8 and binary assets, preserve case-insensitive provenance matching and keep overlap for the complete token length. Unreadable assets fail the privacy check. Source metadata uses bounded descriptor reads with a 64 KiB byte cap; complete large skill bodies and assets remain supported. Axis classification reads only its 20,000-character prefix.

Publication cleans partial staging on copy, rename or interruption failures. The consumer's creator-workspace cleanup starts before private state persistence. Standalone generation refuses credential paths and file aliases inside source, public output or private run trees before tracker writes. All 139 enumerated upstream functions, methods and classes have concise docstrings; NVIDIA copyright, SPDX headers and retained notices remain intact.

The standalone audit refuses variable-expanded or literal remote ADD source operands before registry resolution. Local ADD destinations and flags may contain variables; shell and JSON forms preserve heredoc file bodies. A changed-source control runs the real batch, pipeline and publication code with a fake creator: the new accepted task receives a fresh name, the receipt binds the new source, and the earlier immutable version remains in the corpus. It passes on the pre-fix implementation. The VM runbook now names main's required `b95e8a0c7d21` schema head and its actual predecessor chain; this documentation update performs no migration or deployment.

Dependency notices identify the exact Node 22.19.0 multiarch index, fixed `20260920T000000Z` Debian repository snapshots and npm integrity lock for Codex 0.146.0. A different CLI version requires a trusted operator-supplied image. SkillHub links point to NVIDIA’s separately maintained upstream inventory; no corpus or collection license archive is bundled.

Task privacy checks accept project tests inside the environment build context, including tests in a COPY destination. Parent-path references, actual credential files and private source provenance remain refused. Registry resolution uses one lock per casefolded cache key; its shared cache lock is held only for short map operations. Unrelated and already-cached bases progress while another key is resolving, same-key callers share one lookup, and a failed lookup remains retryable.

The auditor uses GE’s existing Docker dependency parser for the default final-stage closure. External COPY and RUN mount references outside audited FROM images are refused before registry or trial calls; stage aliases and indices remain supported. Quoted RUN flag values are normalized without parsing shell commands. This check does not attest an unspecified alternate build target. Unsupported pins and returned manifest bytes that differ from a valid pin are candidate policy refusals; genuine registry failures retain their infrastructure status.

Credential-directory checks use casefolded task-relative paths, so a workspace under .codex does not make ordinary task assets credentials. Privacy checks hash nonempty private tests and solution files in 64 KiB chunks and refuse byte-identical environment assets even after renaming. Only equality between the exact tests/Dockerfile and environment/Dockerfile recipe paths is exempt; unrelated project tests remain allowed. This static check detects exact copies, not transformed or semantic disclosure. A deeper security review remains deferred.

Generated tasks use Harbor’s existing separate-grader protocol. The host authors an independent offline verifier environment and requires tests/Dockerfile; static revalidation refuses shared mode. Harbor builds the grader from tests/, keeps it out of the solving container, and transfers declared artifacts to their original paths. Host validation restricts transferred paths to /workspace so they cannot replace private grader code or image executables. Creator prompts specify both role recipes and the artifact contract. The auditor applies the public-image policy to each role, pins both Dockerfiles before trials and resolves shared references once. These local fake-boundary checks do not replace a real conversion and solver trial.

A hand-authored local Harbor control passed Oracle 1 and NOP 0 with no trial exceptions and separate verifier mode. The Oracle agent and grader had distinct hostnames; world-only data was absent from the grader, its private rubric was present, and the Oracle asserted that private tests were absent from the agent. Owned containers were removed. The private proof is in separate-grader-control-20261004/proof.json; this control verifies the protocol, not a fresh creator/model conversion.
