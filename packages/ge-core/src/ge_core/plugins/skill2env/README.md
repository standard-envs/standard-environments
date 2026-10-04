# Skill2Env core plugin

This bundled creation tool converts a selected external skill into Harbor task
candidates. It is based on [NVIDIA Research's Skill2Env](https://github.com/NVlabs/Skill2Env),
pinned to `3fe416cecfeb1ac1d62bd1b5e799f8f248c5ba91`. The Apache-2.0 license,
notices and generator image definition remain in `_upstream/`; no skill corpus
is bundled. Imported skills and target projects retain their own licenses.

The built-in descriptor in `plugin.py` registers `skill2env_generate` with the
creation-tool registry. Its factory selects the explicitly configured Docker
or Batch runner. Local generation uses a job-owned supervisor and isolated
credential material; validation runs separately without the creator login.
Conversion is disabled by default. The application and portfolio integration
are supplied by the platform layers above this core package.
