# Upstream Skill2Env

Source: https://github.com/NVlabs/Skill2Env
Revision: 3fe416cecfeb1ac1d62bd1b5e799f8f248c5ba91

Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES.
Apache-2.0 source snapshot; GE adapters live outside this directory.
SkillHub material retains its original licenses; no SkillHub corpus is bundled.

GE modifications to the pinned snapshot:

- `generator.py` accepts trusted Docker isolation arguments, denies command access to native login state, removes blanket shell approval rules, and probes bash enforcement before credential use. Private CLI state is job-owned, execution uses the inspected local image ID, and staged source bytes must match the bundle inventory.
- `bundle.py` counts text lines in bounded chunks and refuses special source descriptors during inventory and metadata reads.
- `prompts.py` aligns file intake, probe replay, dependency provisioning and verifier failure handling with GE task contracts.
- `generator.py` masks native diagnostics with supplied credential values before persistence, classifies retries from native errors rather than agent text, and removes failed creator workspaces.
- `buildaudit.py` hashes complete registry manifests or multiarch indexes, preserving Docker platform selection, refuses pinned-byte mismatches without retries, and pins continued FROM instructions while preserving heredocs. Existing validated mirror approvals retain their content digest and registry selection during auditing. The shared resolver refuses more than 16 distinct image dependencies before registry work.
- `buildaudit.py` rejects Harbor terminal reward-error sidecars; `validation.py` requires finite reward dimensions in [0, 1] and applies the NOP ceiling to every dimension.
- `task_config.py` refuses symlink roots, special trees and linked task configs before authoritative host writes.
- `batch.py` preserves partial-failure acceptance state and rechecks accepted digests when merging prior corpus receipts. `tracker.py` requires new or empty run directories; `cli.py` refuses overlapping input, output and state paths and releases its runner on exit.
- `submit.py` refuses linked configurations and binds org rewrites to regular single-link descriptors. Task validation rejects absolute asset links that cannot survive relocation.
- `buildaudit.py` refuses external Dockerfile frontends and remote ADD sources before registry or Harbor calls; `validation.py` requires exact full Oracle credit. Terminal skill failures count even without creator attempts.
- `pipeline.py` stops publication after cancellation and removes its newly copied task if cancellation arrives during the copy.
- `generator.Dockerfile` pins the official Node multiarch index and signed Debian snapshot. GE-generated `generator-package.json` and `generator-package-lock.json` lock Codex 0.146.0 and native packages with npm integrity hashes; installation disables package scripts.
- `cli.py` refuses local generation before creating run state or calling Docker. GE conversion belongs in its disposable VM runner because shared Docker builders have no per-job storage limit; the private pipeline remains available to that runtime.

The default builder supports the locked Codex version; another version requires a trusted operator-provided image. Local image-ID binding prevents tag changes between inspection and credential use, but does not establish signed publisher provenance. Hosted image signing and shared publication review remain deferred. Local arm64 image build, CLI version and sandbox denial were verified with fake login bytes; no cloud resources were used.

The planner workflow and axis sampler remain upstream. The NOP ceiling remains configurable. Oracle acceptance requires exact full credit; terminal reward errors and invalid dimensions fail acceptance.

GE root-host compatibility (2026-10-08): creator containers use UID/GID 65532
when their trusted phase host is root. Private mount ownership follows that
identity without changing modes or following links. The fake-login probe retains
its refusal checks and reports bounded subprocess diagnostics. Local Docker
checks reproduce UID 0 uid-map failure and UID 65532 success with pinned Codex
0.146.0; hosted conversion and solver validation remain pending.
