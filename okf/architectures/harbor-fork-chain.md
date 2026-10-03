---
type: architecture
title: "Harbor Fork Chain: Pin, Wheels, Install and Proof Identity"
description: "How the pinned Harbor fork commit travels from ge-core's pyproject through staged wheels into each image, and how a running process proves which commit it installed."
resource: "packages/ge-core/src/ge_core/harbor/pin.py"
tags:
  - architecture
  - harbor
  - wheels
  - pin
  - smoke-proofs
timestamp: "2026-10-02T20:00:00Z"
status: stable
sources:
  - "packages/ge-core/pyproject.toml"
  - "packages/ge-core/src/ge_core/harbor/pin.py"
  - "scripts/build_batch_runner_image.py"
  - "scripts/build_hosted_image.py"
  - "images/batch-runner/Dockerfile"
  - "images/control-plane/Dockerfile"
  - "images/egress-sidecar/Dockerfile"
verified:
  by: "claude/harbor-pin-2b214569"
  at: "2026-10-02T20:00:00Z"
  method: "Pin move 2b214569 (2026-10-02): re-read The pin, Wheels and Changing the pin against the diff (pyproject pin lines, uv.lock): stage_harbor_wheels built both wheels from 2b214569 with a manifest, uv lock --check passes, the harbor wheel still carries bin/dns-snoop, and the new GPU support (harbor.environments.docker, #23) touches no pin.py, wheel-staging or proof-identity claim."
  details: "Earlier: Pin move 77fed929 (2026-10-02): re-read The pin, Wheels and Changing the pin against the diff (pyproject pin lines, uv.lock, images/egress-sidecar/Dockerfile): stage_harbor_wheels built both wheels from 77fed929 with a manifest, uv lock --check passes, and the wheel carries the new bin/dns-snoop; pin.py and proof identity are unchanged. Earlier: Earlier: pyjwt 2.14.0 (2026-10-02) changed only that pin, no harbor lines. Earlier: Pin b881e89d (2026-10-02): the Changing the pin steps now name ge-criteria's rewardkit line; read against packages/ge-core/pyproject.toml, packages/ge-criteria/pyproject.toml and uv.lock (uv lock --check passes); pin.py, the wheel staging and proof identity this note describes are unchanged. Earlier: Proof admission (2026-09-30): read against harness_registry._apply_gateway_smoke_proofs; test_an_unproven_wheel_install_still_admits_the_committed_proofs red before, green after. Earlier: Runner provider guard (2026-09-30): build_batch_runner_image.py gained PROVIDER_REPOSITORIES for the default --repository; stage_harbor_wheels and the manifest this note describes are unchanged; re-read against the script. Earlier: Written against pin.py (write_wheel_manifest, installed_harbor_commit, _archive_sha256, _wheel_manifest_commit), stage_harbor_wheels, both Dockerfiles' toolchain install steps and ge doctor's _harbor_commit_of. Red then green: test_harbor_pin (wheel manifest cases), test_harness_registry_integrity (git and wheel installs admit the same committed proofs; direct-port source capture on a proven wheel), both build-script suites and test_local_gate's probe tests. No image was built or pushed."
  status: pass
stale_after: "2027-03-30"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/research/wheel-104d81c8-evidence/README.md"
  - "okf/runbooks/beast-wheel-validation.md"
depends_on: []
implements: []
supersedes: []
---

# Harbor Fork Chain: Pin, Wheels, Install and Proof Identity

## The pin

`packages/ge-core/pyproject.toml` pins `harbor` and `harbor-rewardkit` to one
commit of the private fork (`git+…@<40-hex sha>`). `harbor_pin()` in
`ge_core/harbor/pin.py` reads that declaration from ge-core's installed
metadata, refuses a branch or tag, and refuses entries that name two commits.

## Wheels

The images never resolve the private fork. The fork is private, and a build
that resolved it would need a GitHub credential. Instead, `stage_harbor_wheels`
in `scripts/build_batch_runner_image.py` clones the fork on the build host,
checks that `HEAD` is the pinned commit, builds both wheels, and moves them
into the stage directory. It then writes `harbor-wheels.json` beside them with
`write_wheel_manifest`:

```json
{"schema_version": 1, "url": "<fork>", "commit": "<pin>",
 "wheels": [{"filename": "harbor-0.22.0-py3-none-any.whl", "digest": "sha256:<hex>"}, …]}
```

Both image builders call it: `build_batch_runner_image.stage()` for the
toolchain, and `build_hosted_image._stage_control_plane()` for the control
plane. Two separate builds at `104d81c8` produced the same `harbor` wheel: the
digest recorded in
`okf/research/wheel-104d81c8-evidence/wheel-hashes-104d81c8.json` on 2026-09-11
equals the hash prod's install recorded on 2026-09-30.

## Two install paths

- **Git install** (the laptop dev stack, beast checkouts). uv installs from
  the pin, and PEP 610's `direct_url.json` records `vcs_info.commit_id`.
- **Wheel install** (the control-plane and batch-runner images). pip installs
  `/stage/*.whl`, and `direct_url.json` records only `archive_info` with the
  wheel's sha256. Both Dockerfiles copy the manifest out of `/stage` to
  `/opt/ge/harbor-wheels.json` (`pin.WHEEL_MANIFEST_PATH`) before
  `rm -rf /stage`. The batch-runner build also fails unless the manifest names
  the sha256 of the wheel it installed.

## Proof identity

`installed_harbor_commit()` returns `vcs_info.commit_id` for a git install.
For a wheel install, it returns the manifest's commit when a manifest row
carries the sha256 pip recorded. It returns `None` when nothing proves a
commit: no manifest, a hash the manifest does not list, disagreeing hash
fields, or a malformed manifest. The function reports what was installed. Its
callers compare that with the pin:

- `harness_registry._current_source()` goes into every smoke proof's
  `harbor_source` as provenance. Since 2026-09-30 `_apply_gateway_smoke_proofs`
  admits a committed proof by harness and wire protocol only, so a git install,
  a wheel install and an unproven install all admit the same proofs.
- `source_identity._current_harbor_source_pairs()` gates direct-port agents
  (`begin_direct_port_source`). On an unproven install it raises, so direct
  ports inside the batch runner need the manifest.
- `ge doctor` (`_harbor_commit_of` in `cli/src/ge_cli/main.py`) asks the harbor
  binary's own interpreter through `installed_harbor_commit`. It falls back to
  `vcs_info` when that interpreter has no ge-core.

## Changing the pin

To change the pin:

1. Edit the two pin lines in `packages/ge-core/pyproject.toml` and the
   `harbor-rewardkit` line in `packages/ge-criteria/pyproject.toml`, then run
   `uv lock`; `uv lock --check` must pass. (The 2026-10-02 moves to `b881e89d`
   and to `2b214569`, harbor-patches#20/#21 egress sidecar for services with
   explicit networks plus #23 Docker GPU support, changed those three lines and
   the five lock entries.)
2. Rebuild the control-plane and batch-runner images. Staging records the new
   commit and hashes itself.
3. If the new Harbor adds a file to its egress sidecar context
   (`harbor-docker-egress-control-sidecar/`), add a `COPY` for it to
   `images/egress-sidecar/Dockerfile`; `2b214569` carries `bin/dns-snoop` (added by #21), and
   `test_gcp_batch_egress` asserts the context and the Dockerfile COPY lines list the same files.
4. Nothing else: retained proofs stay admitted, and discovery re-derives each
   harness's facts from the new Harbor, failing only on real provider drift.

No other code, Dockerfile or committed manifest changes. A new image that installs
Harbor wheels needs one line that copies the staged manifest to
`/opt/ge/harbor-wheels.json`.

## Runner contract recipe and hosted metadata (2026-10-02)

The batch image now carries the executable Dockerfile recipe hash (`ge.recipe`). The contract formulas retain Harbor, dependency and bootstrap inputs until automatic preparation is enabled, so this foundation does not invalidate existing images. Hosted control-plane builds stage `runner-contract.json` beside the per-job wheels, preserving that expected contract without a git checkout.

Fresh registry probes return an immutable digest for the caller to retain. The shared tag cache records completed lookups and can change when a concurrent probe finishes; it does not bind a later tag lookup to an earlier probe.
