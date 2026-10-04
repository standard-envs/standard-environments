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
- `generator.py` classifies retries from native errors rather than agent text.
- `buildaudit.py` hashes complete registry manifests or multiarch indexes, preserving Docker platform selection, refuses pinned-byte mismatches without retries, and pins continued FROM instructions while preserving heredocs.
- `buildaudit.py` rejects Harbor terminal reward-error sidecars; `validation.py` requires finite reward dimensions in [0, 1] and applies the NOP ceiling to every dimension.
- `task_config.py` refuses symlink roots, special trees and linked task configs before authoritative host writes.
- `batch.py` binds resume markers to structurally valid retained task trees and their accepted digests; `cli.py` always cancels and closes its runner on exit.
- `pipeline.py` stops publication after cancellation and removes its newly copied task if cancellation arrives during the copy.
- `generator.Dockerfile` pins the official Node multiarch index and signed Debian snapshot. GE-generated `generator-package.json` and `generator-package-lock.json` lock Codex 0.146.0 and native packages with npm integrity hashes; installation disables package scripts.

The default builder supports the locked Codex version; another version requires a trusted operator-provided image. Local image-ID binding prevents tag changes between inspection and credential use, but does not establish signed publisher provenance. Hosted image signing and shared publication review remain deferred. Local arm64 image build, CLI version and sandbox denial were verified with fake login bytes; no cloud resources were used.

The planner workflow and axis sampler remain upstream. Oracle pass thresholds remain configurable; terminal reward errors and invalid dimensions now fail acceptance.
