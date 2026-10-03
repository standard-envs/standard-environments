# Upstream Skill2Env

Source: https://github.com/NVlabs/Skill2Env
Revision: 3fe416cecfeb1ac1d62bd1b5e799f8f248c5ba91

Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES.
Apache-2.0 source snapshot; GE adapters live outside this directory.
SkillHub material retains its original licenses.

GE modification: generator.py accepts trusted Docker isolation arguments, denies
command access to native login state, removes blanket shell approval rules, and
probes bash enforcement before credential use; private CLI state is job-owned.
GE modification: bundle.py counts text lines in bounded chunks during intake.
GE modification: prompts.py aligns file intake, probe replay, dependency provisioning,
and verifier failure handling with GE's task contracts.
GE modification: generator.py classifies retries from native errors rather than agent text.
GE modification: buildaudit.py verifies pinned registry bytes through Buildx, refuses
mismatches without retries, and pins continued FROM instructions while preserving heredocs.
The planner workflow, axis sampler, and Oracle/NOP acceptance criteria remain upstream.
