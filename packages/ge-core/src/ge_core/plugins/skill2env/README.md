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

Local Docker also requires the existing egress sidecar image setting. Set
`SIDECAR_DIGEST_REFERENCE` to an operator-verified repository reference ending
in `@sha256:<64 lowercase hex characters>`, then export it before starting GE:

```sh
export GE_GCPBATCH__EGRESS_SIDECAR_IMAGE="$SIDECAR_DIGEST_REFERENCE"
```

This setting selects the image on the local Docker daemon. Both local phases
pull its pinned digest and include that reference in a trusted, process-local
Harbor build context. Its content-addressed aliases cover the creator network
and the native Docker platform, so another image pin cannot overwrite them.
Readiness refuses a missing or mutable reference and invalid hostname allowlists.
